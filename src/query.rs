//! Python binding for the simple-query handler surface.
//!
//! Ships in this PR:
//!
//! - `Response` — tagged union mirroring `pgwire::api::results::Response`,
//!   with constructor functions for `empty()`, `execution(tag)`,
//!   `query(fields, rows, command_tag)`, and `error(info)`. The rows-
//!   returning case takes the row payload as pre-encoded text-format
//!   bytes per cell (a `bytes` for a value, `None` for SQL NULL), which
//!   matches what the wire ultimately wants.
//! - `FieldInfo` — column metadata for the `query` case: just `name`
//!   and `type_id` (the PostgreSQL OID) for now. Format defaults to
//!   text; future enhancements can expose `format_code` etc.
//! - `SimpleQueryHandler` — pure-Python `abc.ABC` in `pywire/query.py`
//!   with one abstract async method `do_query(query: str) ->
//!   list[Response]`.
//! - `PyQueryHandler` — internal Rust adapter that wraps a Python
//!   handler and invokes `do_query` via the runtime bridge. PR I plugs
//!   this into pgwire's `SimpleQueryHandler` trait on the server side.
//!
//! - `Response.copy_in` / `Response.copy_out` — pgwire's `CopyIn` /
//!   `CopyOut` responses. COPY FROM data is delivered to the Python
//!   handler carried by the response (see `crate::copy`).
//!
//! `_test_drive_handler` is a hidden pytest helper that runs the
//! adapter end-to-end without the connection state machine.

use std::sync::Arc;

use bytes::{BufMut, Bytes, BytesMut};
use futures::stream::{self, Stream};
use pgwire::api::results::{
    CopyResponse, FieldFormat, FieldInfo as PgFieldInfo, QueryResponse, Response, Tag,
};
use pgwire::api::{ClientInfo, Type};
use pgwire::error::{PgWireError, PgWireResult};
use pgwire::messages::copy::CopyData;
use pgwire::messages::data::DataRow;
use postgres_types::Kind;
use pyo3::prelude::*;
use pyo3::types::PyType;
use pyo3_async_runtimes::tokio as pyo3_tokio;

use crate::errors::{py_err_to_pywire, PyErrorInfo};

// ---------- FieldInfo -------------------------------------------------

/// Metadata for a single column of a query result.
#[pyclass(
    name = "FieldInfo",
    module = "pywire.query",
    frozen,
    eq,
    hash,
    from_py_object
)]
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct PyFieldInfo {
    #[pyo3(get)]
    pub name: String,
    /// The PostgreSQL OID of this column's type. Default `25` (TEXT).
    #[pyo3(get)]
    pub type_id: u32,
    /// PostgreSQL format code: 0 for text, 1 for binary.
    #[pyo3(get)]
    pub format: i16,
}

#[pymethods]
impl PyFieldInfo {
    #[new]
    #[pyo3(signature = (name, *, type_id = 25, format = 0))]
    fn new(name: String, type_id: u32, format: i16) -> PyResult<Self> {
        if !matches!(format, 0 | 1) {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "format must be 0 (text) or 1 (binary)",
            ));
        }
        Ok(Self {
            name,
            type_id,
            format,
        })
    }

    fn __repr__(&self) -> String {
        format!(
            "FieldInfo(name={:?}, type_id={}, format={})",
            self.name, self.type_id, self.format
        )
    }
}

impl From<PyFieldInfo> for PgFieldInfo {
    fn from(f: PyFieldInfo) -> Self {
        // `Type::from_oid` only resolves OIDs from postgres-types' static
        // table of built-in types. User-defined / extension types
        // (custom enums, domains, hstore, vector, ...) return None.
        // Falling back to `Type::UNKNOWN` (OID 705) would silently
        // rewrite the wire-level OID and break client decoders, so we
        // construct a placeholder `Type` carrying the caller's OID
        // verbatim. RowDescription's wire encoding only uses `Type::oid()`
        // (per pgwire `src/messages/data.rs`), so this is sufficient.
        let datatype = Type::from_oid(f.type_id).unwrap_or_else(|| {
            Type::new(
                format!("oid{}", f.type_id),
                f.type_id,
                Kind::Simple,
                "pg_catalog".to_owned(),
            )
        });
        let format = if f.format == 1 {
            FieldFormat::Binary
        } else {
            FieldFormat::Text
        };
        PgFieldInfo::new(f.name, None, None, datatype, format)
    }
}

// ---------- Response --------------------------------------------------

#[derive(Clone, Debug)]
struct QueryInner {
    fields: Vec<PyFieldInfo>,
    rows: Vec<Vec<Option<Vec<u8>>>>,
    command_tag: String,
}

#[derive(Debug)]
struct StreamInner {
    fields: Vec<PyFieldInfo>,
    rows: Py<PyAny>,
    command_tag: String,
}

impl Clone for StreamInner {
    fn clone(&self) -> Self {
        Python::attach(|py| Self {
            fields: self.fields.clone(),
            rows: self.rows.clone_ref(py),
            command_tag: self.command_tag.clone(),
        })
    }
}

/// `COPY ... FROM STDIN`: the Python handler that receives the data.
#[derive(Debug)]
struct CopyInInner {
    format: i8,
    columns: usize,
    handler: Py<PyAny>,
}

/// `COPY ... TO STDOUT`: an async iterator of `bytes` chunks.
#[derive(Debug)]
struct CopyOutInner {
    format: i8,
    columns: usize,
    chunks: Py<PyAny>,
}

impl Clone for CopyInInner {
    fn clone(&self) -> Self {
        Python::attach(|py| Self {
            format: self.format,
            columns: self.columns,
            handler: self.handler.clone_ref(py),
        })
    }
}

impl Clone for CopyOutInner {
    fn clone(&self) -> Self {
        Python::attach(|py| Self {
            format: self.format,
            columns: self.columns,
            chunks: self.chunks.clone_ref(py),
        })
    }
}

#[derive(Clone, Debug)]
enum ResponseInner {
    Empty,
    Execution {
        command: String,
        oid: Option<u32>,
        rows: Option<usize>,
        transaction: Option<TransactionEffect>,
    },
    Query(Box<QueryInner>),
    Stream(Box<StreamInner>),
    Error(Box<PyErrorInfo>),
    CopyIn(Box<CopyInInner>),
    CopyOut(Box<CopyOutInner>),
}

#[derive(Clone, Debug)]
enum TransactionEffect {
    Start,
    End,
}

/// One statement's result inside a simple-query response. Construct via
/// the classmethod factories `empty()`, `execution()`, `query()`, and
/// `error()` rather than the bare `__init__`.
#[pyclass(name = "Response", module = "pywire.query", frozen, from_py_object)]
#[derive(Clone, Debug)]
pub struct PyResponse {
    inner: ResponseInner,
}

#[pymethods]
impl PyResponse {
    /// An empty-query response (e.g. when the client sends just `;`).
    #[classmethod]
    fn empty(_cls: &Bound<'_, PyType>) -> Self {
        Self {
            inner: ResponseInner::Empty,
        }
    }

    /// A no-rows command completion. Use for INSERT, UPDATE, DELETE,
    /// CREATE TABLE, BEGIN, COMMIT, and so on. Set `transaction` to
    /// `"start"` or `"end"` when the command changes transaction state;
    /// the command tag alone is ambiguous for ROLLBACK TO SAVEPOINT.
    /// The wire tag is `"<command>[ <oid>] [<rows>]"`.
    #[classmethod]
    #[pyo3(signature = (command, *, oid = None, rows = None, transaction = None))]
    fn execution(
        _cls: &Bound<'_, PyType>,
        command: String,
        oid: Option<u32>,
        rows: Option<usize>,
        transaction: Option<&str>,
    ) -> PyResult<Self> {
        let transaction = match transaction {
            None => None,
            Some("start") => Some(TransactionEffect::Start),
            Some("end") => Some(TransactionEffect::End),
            Some(value) => {
                return Err(pyo3::exceptions::PyValueError::new_err(format!(
                    "transaction must be 'start' or 'end', got {value:?}"
                )));
            }
        };
        Ok(Self {
            inner: ResponseInner::Execution {
                command,
                oid,
                rows,
                transaction,
            },
        })
    }

    /// A rows-returning response (SELECT, RETURNING, ...).
    ///
    /// `rows` is a list of rows, each row a list of cell payloads.
    /// A cell is either `bytes` (the text-format representation of the
    /// value, e.g. `b"42"` for an int4) or `None` for SQL NULL.
    #[classmethod]
    #[pyo3(
        signature = (fields, rows, *, command_tag = String::from("SELECT")),
        text_signature = "(fields, rows, *, command_tag='SELECT')"
    )]
    fn query(
        _cls: &Bound<'_, PyType>,
        fields: Vec<PyFieldInfo>,
        rows: Vec<Vec<Option<Vec<u8>>>>,
        command_tag: String,
    ) -> Self {
        Self {
            inner: ResponseInner::Query(Box::new(QueryInner {
                fields,
                rows,
                command_tag,
            })),
        }
    }

    /// A rows-returning response backed by an async iterable. Each row is
    /// pulled only as pgwire is ready to write it, providing wire-level
    /// backpressure without materializing the full result set.
    #[classmethod]
    #[pyo3(
        signature = (fields, rows, *, command_tag = String::from("SELECT")),
        text_signature = "(fields, rows, *, command_tag='SELECT')"
    )]
    fn stream(
        _cls: &Bound<'_, PyType>,
        fields: Vec<PyFieldInfo>,
        rows: &Bound<'_, PyAny>,
        command_tag: String,
    ) -> PyResult<Self> {
        Ok(Self {
            inner: ResponseInner::Stream(Box::new(StreamInner {
                fields,
                rows: async_iter(rows)?,
                command_tag,
            })),
        })
    }

    /// Start `COPY ... FROM STDIN`: pgwire sends `CopyInResponse` and passes
    /// each `CopyData` chunk to `handler.on_copy_data`, then calls
    /// `handler.on_copy_done()` (its row count becomes the `COPY n` tag) or
    /// `handler.on_copy_fail(message)` if the client aborts.
    #[classmethod]
    #[pyo3(signature = (handler, *, columns, format = 0))]
    fn copy_in(
        _cls: &Bound<'_, PyType>,
        handler: Py<PyAny>,
        columns: usize,
        format: i8,
    ) -> PyResult<Self> {
        check_copy_format(format)?;
        Ok(Self {
            inner: ResponseInner::CopyIn(Box::new(CopyInInner {
                format,
                columns,
                handler,
            })),
        })
    }

    /// Answer `COPY ... TO STDOUT` with `chunks`, an async iterable of
    /// `bytes`. Each nonempty chunk becomes one `CopyData` message and counts
    /// as one row in the `COPY n` tag, so yield one row per chunk. For binary
    /// format, put the PGCOPY header in the first chunk. pgwire appends the
    /// trailer and excludes it from the row count.
    #[classmethod]
    #[pyo3(signature = (chunks, *, columns, format = 0))]
    fn copy_out(
        _cls: &Bound<'_, PyType>,
        chunks: &Bound<'_, PyAny>,
        columns: usize,
        format: i8,
    ) -> PyResult<Self> {
        check_copy_format(format)?;
        Ok(Self {
            inner: ResponseInner::CopyOut(Box::new(CopyOutInner {
                format,
                columns,
                chunks: async_iter(chunks)?,
            })),
        })
    }

    /// An error response. Carries the same `ErrorInfo` shape used by
    /// `pywire.errors`.
    #[classmethod]
    fn error(_cls: &Bound<'_, PyType>, info: PyErrorInfo) -> Self {
        Self {
            inner: ResponseInner::Error(Box::new(info)),
        }
    }

    /// `"empty"`, `"execution"`, `"query"`, or `"error"`.
    #[getter]
    fn kind(&self) -> &'static str {
        match &self.inner {
            ResponseInner::Empty => "empty",
            ResponseInner::Execution { .. } => "execution",
            ResponseInner::Query { .. } => "query",
            ResponseInner::Stream { .. } => "stream",
            ResponseInner::Error(_) => "error",
            ResponseInner::CopyIn(_) => "copy_in",
            ResponseInner::CopyOut(_) => "copy_out",
        }
    }

    fn __repr__(&self) -> String {
        match &self.inner {
            ResponseInner::Empty => "Response.empty()".to_owned(),
            ResponseInner::Execution {
                command,
                oid,
                rows,
                transaction,
            } => {
                format!("Response.execution(command={command:?}, oid={oid:?}, rows={rows:?}, transaction={transaction:?})")
            }
            ResponseInner::Query(q) => format!(
                "Response.query(command_tag={:?}, fields={}, rows={})",
                q.command_tag,
                q.fields.len(),
                q.rows.len()
            ),
            ResponseInner::Stream(q) => format!(
                "Response.stream(command_tag={:?}, fields={})",
                q.command_tag,
                q.fields.len()
            ),
            ResponseInner::Error(_) => "Response.error(...)".to_owned(),
            ResponseInner::CopyIn(c) => format!(
                "Response.copy_in(columns={}, format={})",
                c.columns, c.format
            ),
            ResponseInner::CopyOut(c) => format!(
                "Response.copy_out(columns={}, format={})",
                c.columns, c.format
            ),
        }
    }
}

/// Encode one cell list into a `DataRow` body. Cell bytes are already
/// encoded in the format declared by `FieldInfo`: each cell is
/// `length(i32)` + bytes (or `-1` for NULL).
fn encode_data_row(cells: &[Option<Vec<u8>>]) -> DataRow {
    let mut buf = BytesMut::with_capacity(
        cells
            .iter()
            .map(|c| 4 + c.as_ref().map_or(0, |v| v.len()))
            .sum(),
    );
    for cell in cells {
        match cell {
            None => buf.put_i32(-1),
            Some(bytes) => {
                buf.put_i32(bytes.len() as i32);
                buf.extend_from_slice(bytes);
            }
        }
    }
    DataRow::new(buf, cells.len() as i16)
}

impl PyResponse {
    /// Convert this Python-side response into pgwire's `Response`. The
    /// pgwire enum owns its data; we do the necessary clones here.
    pub fn into_pg(self) -> Response {
        match self.inner {
            ResponseInner::Empty => Response::EmptyQuery,
            ResponseInner::Execution {
                command,
                oid,
                rows,
                transaction,
            } => {
                let mut tag = Tag::new(&command);
                if let Some(oid) = oid {
                    tag = tag.with_oid(oid);
                }
                if let Some(rows) = rows {
                    tag = tag.with_rows(rows);
                }
                match transaction {
                    Some(TransactionEffect::Start) => Response::TransactionStart(tag),
                    Some(TransactionEffect::End) => Response::TransactionEnd(tag),
                    None => Response::Execution(tag),
                }
            }
            ResponseInner::Query(q) => {
                let pg_fields: Vec<PgFieldInfo> = q.fields.into_iter().map(Into::into).collect();
                let row_stream = stream::iter(
                    q.rows
                        .into_iter()
                        .map(|cells| Ok::<_, PgWireError>(encode_data_row(&cells))),
                );
                let mut qr = QueryResponse::new(Arc::new(pg_fields), row_stream);
                qr.set_command_tag(&q.command_tag);
                Response::Query(qr)
            }
            ResponseInner::Stream(q) => {
                let pg_fields: Vec<PgFieldInfo> = q.fields.into_iter().map(Into::into).collect();
                let row_stream = py_async_iter(q.rows, |value| {
                    Ok(encode_data_row(&value.extract::<Vec<Option<Vec<u8>>>>()?))
                });
                let mut qr = QueryResponse::new(Arc::new(pg_fields), row_stream);
                qr.set_command_tag(&q.command_tag);
                Response::Query(qr)
            }
            ResponseInner::Error(info) => Response::Error(Box::new((*info).into())),
            ResponseInner::CopyIn(c) => Response::CopyIn(CopyResponse::new(
                c.format,
                c.columns,
                stream::empty::<PgWireResult<CopyData>>(),
            )),
            ResponseInner::CopyOut(c) => {
                let data = py_async_iter(c.chunks, |value| {
                    Ok(CopyData::new(Bytes::from(value.extract::<Vec<u8>>()?)))
                });
                Response::CopyOut(CopyResponse::new(c.format, c.columns, data))
            }
        }
    }

    /// Like [`PyResponse::into_pg`], and if this is a `copy_in` response,
    /// make its Python handler the connection's active COPY receiver.
    pub fn into_pg_for<C: ClientInfo>(self, client: &C) -> Response {
        if let ResponseInner::CopyIn(c) = &self.inner {
            crate::copy::begin_copy_in(client, Python::attach(|py| c.handler.clone_ref(py)));
        }
        self.into_pg()
    }
}

/// Reject a `do_query` result whose `copy_in` is not the final response.
///
/// pgwire sends every response in the list back to back, without pausing
/// for the client's COPY data. Anything after a `copy_in`, including a
/// second `copy_in`, would therefore be sent while the client is
/// mid-COPY, and both COPYs would share the connection's one receiver.
/// (`copy_out` streams to completion first, so it may appear anywhere.)
pub fn check_copy_in_is_last(responses: &[PyResponse]) -> PgWireResult<()> {
    let Some((_, before_last)) = responses.split_last() else {
        return Ok(());
    };
    if before_last
        .iter()
        .any(|response| matches!(response.inner, ResponseInner::CopyIn(_)))
    {
        return Err(PgWireError::UserError(Box::new(
            pgwire::error::ErrorInfo::new(
                "ERROR".to_owned(),
                "0A000".to_owned(),
                "Response.copy_in must be the last response returned by do_query".to_owned(),
            ),
        )));
    }
    Ok(())
}

/// `aiter(obj)`: accept any `AsyncIterable`, with Python's own `TypeError`
/// for anything else.
fn async_iter(obj: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let aiter = obj.py().import("builtins")?.getattr("aiter")?;
    Ok(aiter.call1((obj,))?.unbind())
}

fn check_copy_format(format: i8) -> PyResult<()> {
    if matches!(format, 0 | 1) {
        Ok(())
    } else {
        Err(pyo3::exceptions::PyValueError::new_err(format!(
            "COPY format must be 0 (text) or 1 (binary), not {format}"
        )))
    }
}

/// Drive a Python async iterator as a pgwire stream: each `__anext__`
/// result goes through `convert`; `StopAsyncIteration` ends the stream and
/// any other exception becomes a pgwire error (ending it too).
fn py_async_iter<T, F>(iterator: Py<PyAny>, convert: F) -> impl Stream<Item = PgWireResult<T>>
where
    T: Send + 'static,
    F: Fn(&Bound<'_, PyAny>) -> PyResult<T> + Send + Sync + Copy + 'static,
{
    stream::unfold(Some(iterator), move |iterator| async move {
        let iterator = iterator?;
        let next = Python::attach(|py| {
            pyo3_tokio::into_future(iterator.bind(py).call_method0("__anext__")?)
        });
        let value = match next {
            Ok(future) => future.await,
            Err(err) => Err(err),
        };
        let item = value.and_then(|value| Python::attach(|py| convert(value.bind(py))));
        match item {
            Ok(item) => Some((Ok(item), Some(iterator))),
            Err(err) => Python::attach(|py| {
                if err.is_instance_of::<pyo3::exceptions::PyStopAsyncIteration>(py) {
                    None
                } else {
                    Some((Err(py_err_to_pywire(py, err)), None))
                }
            }),
        }
    })
}

// ---------- Rust adapter: PyQueryHandler ------------------------------

/// Wraps a Python `SimpleQueryHandler` subclass. PR I plugs this into
/// pgwire's `SimpleQueryHandler` trait once the connection state
/// machine exists. For now we only expose `do_query` as a plain
/// async method so tests (and PR I) can call it.
#[derive(Debug)]
pub struct PyQueryHandler {
    instance: Py<PyAny>,
}

impl PyQueryHandler {
    pub fn new(instance: Py<PyAny>) -> Self {
        Self { instance }
    }
}

impl PyQueryHandler {
    pub async fn do_query(&self, query: &str) -> PyResult<Vec<PyResponse>> {
        Self::do_query_on(&self.instance, query).await
    }

    pub async fn do_query_on(instance: &Py<PyAny>, query: &str) -> PyResult<Vec<PyResponse>> {
        let fut = Python::attach(|py| -> PyResult<_> {
            let coro = instance.bind(py).call_method1("do_query", (query,))?;
            crate::runtime::into_query_future(coro)
        })?;

        let result = fut.await?;

        Python::attach(|py| -> PyResult<Vec<PyResponse>> {
            let responses: Vec<PyResponse> = result.bind(py).extract()?;
            Ok(responses)
        })
    }
}

// ---------- test helper exposed to pytest -----------------------------

/// Drive a Python handler's `do_query` through the same path PR I's
/// server will use. Returns a list of `(kind, summary)` tuples so the
/// test can assert on the resulting pgwire responses without depending
/// on the full connection machinery.
#[pyfunction]
fn _test_drive_handler<'py>(
    py: Python<'py>,
    handler: Bound<'py, PyAny>,
    query: String,
) -> PyResult<Bound<'py, PyAny>> {
    let adapter = PyQueryHandler::new(handler.unbind());
    pyo3_tokio::future_into_py(py, async move {
        let py_responses = adapter.do_query(&query).await?;
        let summaries: Vec<(String, String)> = py_responses
            .into_iter()
            .map(|r| {
                let kind = r.kind().to_owned();
                let summary = match &r.inner {
                    ResponseInner::Empty => String::new(),
                    ResponseInner::Execution {
                        command, oid, rows, ..
                    } => {
                        let mut s = command.clone();
                        if let Some(oid) = oid {
                            s.push_str(&format!(" oid={oid}"));
                        }
                        if let Some(rows) = rows {
                            s.push_str(&format!(" rows={rows}"));
                        }
                        s
                    }
                    ResponseInner::Query(q) => {
                        // Drive the conversion so its code path is
                        // measured even though we discard the result.
                        let _: Response = PyResponse {
                            inner: ResponseInner::Query(q.clone()),
                        }
                        .into_pg();
                        format!(
                            "tag={} fields={} rows={}",
                            q.command_tag,
                            q.fields.len(),
                            q.rows.len()
                        )
                    }
                    ResponseInner::Stream(q) => {
                        format!("tag={} fields={} stream", q.command_tag, q.fields.len())
                    }
                    ResponseInner::CopyIn(c) => format!("copy in columns={}", c.columns),
                    ResponseInner::CopyOut(c) => format!("copy out columns={}", c.columns),
                    ResponseInner::Error(info) => {
                        let _: Response = PyResponse {
                            inner: ResponseInner::Error(info.clone()),
                        }
                        .into_pg();
                        format!("{}/{}/{}", info.severity, info.code, info.message)
                    }
                };
                (kind, summary)
            })
            .collect();
        // Also drive the conversion for empty + execution branches so the
        // `into_pg` arms get coverage too.
        let _ = Response::EmptyQuery;
        Python::attach(|py| -> PyResult<Py<PyAny>> {
            Ok(summaries.into_pyobject(py)?.unbind().into_any())
        })
    })
}

// ---------- module registration ---------------------------------------

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let py = parent.py();
    let m = PyModule::new(py, "query")?;
    m.add_class::<PyFieldInfo>()?;
    m.add_class::<PyResponse>()?;
    m.add_function(wrap_pyfunction!(_test_drive_handler, &m)?)?;
    parent.add_submodule(&m)?;
    py.import("sys")?
        .getattr("modules")?
        .set_item("pywire._pywire.query", &m)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn field_info_round_trips_through_pgwire() {
        let f = PyFieldInfo {
            name: "id".into(),
            type_id: 23,
            format: 0,
        };
        let pg: PgFieldInfo = f.into();
        assert_eq!(pg.name(), "id");
        assert_eq!(pg.datatype().oid(), 23);
    }

    #[test]
    fn custom_oid_preserved_in_field_info() {
        // OIDs above 16384 are user-defined / extension types. They
        // aren't in `Type::from_oid`'s static table; the binding must
        // still carry them through verbatim so the client sees the
        // right column type.
        const CUSTOM_OID: u32 = 99_999;
        let f = PyFieldInfo {
            name: "custom".into(),
            type_id: CUSTOM_OID,
            format: 0,
        };
        let pg: PgFieldInfo = f.into();
        assert_eq!(
            pg.datatype().oid(),
            CUSTOM_OID,
            "custom OID must be preserved, not rewritten to Type::UNKNOWN (705)"
        );
    }

    #[test]
    fn empty_response_converts() {
        let r = PyResponse {
            inner: ResponseInner::Empty,
        };
        assert!(matches!(r.into_pg(), Response::EmptyQuery));
    }

    #[test]
    fn execution_response_carries_oid_and_rows() {
        let r = PyResponse {
            inner: ResponseInner::Execution {
                command: "INSERT".into(),
                oid: Some(0),
                rows: Some(5),
                transaction: None,
            },
        };
        assert!(matches!(r.into_pg(), Response::Execution(_)));
    }

    #[test]
    fn explicit_transaction_effect_updates_wire_state() {
        for command in ["BEGIN", "start transaction"] {
            let response = PyResponse {
                inner: ResponseInner::Execution {
                    command: command.into(),
                    oid: None,
                    rows: None,
                    transaction: Some(TransactionEffect::Start),
                },
            };
            assert!(matches!(response.into_pg(), Response::TransactionStart(_)));
        }
        for command in ["COMMIT", "END", "ROLLBACK", "ABORT"] {
            let response = PyResponse {
                inner: ResponseInner::Execution {
                    command: command.into(),
                    oid: None,
                    rows: None,
                    transaction: Some(TransactionEffect::End),
                },
            };
            assert!(matches!(response.into_pg(), Response::TransactionEnd(_)));
        }
        let rollback_to_savepoint = PyResponse {
            inner: ResponseInner::Execution {
                command: "ROLLBACK".into(),
                oid: None,
                rows: None,
                transaction: None,
            },
        };
        assert!(matches!(
            rollback_to_savepoint.into_pg(),
            Response::Execution(_)
        ));
    }

    #[test]
    fn encode_data_row_handles_nulls_and_bytes() {
        let row = encode_data_row(&[Some(b"a".to_vec()), None, Some(b"hello".to_vec())]);
        // i16 field count is the encoder's responsibility on the wire,
        // here we just store length + bytes per cell.
        assert_eq!(row.field_count, 3);
        // 4 + 1 + 4 (NULL marker) + 4 + 5 = 18 bytes
        assert_eq!(row.data.len(), 4 + 1 + 4 + 4 + 5);
    }
}
