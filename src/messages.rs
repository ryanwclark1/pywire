//! Python binding for the foundational `pgwire::messages` codec layer.
//!
//! In scope for this first messages PR (`pywire.messages`):
//!
//! Frontend:
//!   - `Startup`         (frontend, no type tag)
//!   - `Query`           (`'Q'`)
//!   - `Terminate`       (`'X'`)
//!
//! Backend:
//!   - `ReadyForQuery`   (`'Z'`)   + `TransactionStatus` enum
//!   - `CommandComplete` (`'C'`)
//!   - `RowDescription`  (`'T'`)   + `FieldDescription` row entries
//!   - `DataRow`         (`'D'`)
//!   - `ErrorResponse`   (`'E'`)
//!
//! Every class supports:
//!
//! - construction from Python with named fields
//! - `.encode() -> bytes`        (full wire frame, including type tag + length)
//! - `Class.decode(data) -> ...` (parses a single full wire frame; raises
//!   `pywire.errors.ProtocolError` on malformed input)
//! - `__eq__` and a `__repr__` that includes every field
//!
//! Extended-query, COPY, startup/auth and notice messages live in
//! `crate::messages_ext` and register into the same Python module.

use bytes::BytesMut;
use pgwire::error::PgWireError;
use pgwire::messages::{
    data::{
        DataRow as PgDataRow, FieldDescription as PgFieldDescription,
        RowDescription as PgRowDescription,
    },
    response::{
        CommandComplete as PgCommandComplete, ErrorResponse as PgErrorResponse,
        ReadyForQuery as PgReadyForQuery, TransactionStatus as PgTransactionStatus,
    },
    simplequery::Query as PgQuery,
    startup::Startup as PgStartup,
    terminate::Terminate as PgTerminate,
    DecodeContext, Message, PgWireBackendMessage as Backend, PgWireFrontendMessage as Frontend,
    ProtocolVersion, SslNegotiationMetaMessage as Negotiation,
};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyType};
use pyo3::IntoPyObjectExt;

use crate::errors::pywire_to_py_err;

// ---------- shared codec helpers ----------------------------------------

pub(crate) fn encode_to_pybytes<'py, T: Message>(
    py: Python<'py>,
    msg: &T,
) -> PyResult<Bound<'py, PyBytes>> {
    let mut buf = BytesMut::new();
    msg.encode(&mut buf).map_err(pywire_to_py_err)?;
    Ok(PyBytes::new(py, &buf))
}

pub(crate) fn decode_from_slice<T: Message>(data: &[u8]) -> PyResult<T> {
    let mut buf = BytesMut::from(data);
    let ctx = DecodeContext::default();
    match T::decode(&mut buf, &ctx).map_err(pywire_to_py_err)? {
        Some(msg) => Ok(msg),
        None => Err(PyValueError::new_err(
            "incomplete message: input bytes are shorter than the declared length",
        )),
    }
}

// ---------- TransactionStatus (ReadyForQuery indicator) -----------------

/// Transaction status reported by the backend in `ReadyForQuery`.
#[pyclass(
    name = "TransactionStatus",
    module = "pywire.messages",
    frozen,
    eq,
    hash,
    eq_int
)]
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum PyTransactionStatus {
    /// Not currently in a transaction (`'I'`).
    Idle,
    /// Inside a transaction block (`'T'`).
    Transaction,
    /// Inside a failed transaction block (`'E'`).
    Error,
}

impl FromPyObject<'_, '_> for PyTransactionStatus {
    type Error = PyErr;

    fn extract(obj: Borrowed<'_, '_, PyAny>) -> PyResult<Self> {
        // PyO3's generated extraction clones even Copy enums, which triggers
        // clone_on_copy on Rust 1.99. Preserve value extraction with a copy.
        Ok(*obj.cast::<Self>()?.try_borrow()?)
    }
}

impl From<PgTransactionStatus> for PyTransactionStatus {
    fn from(s: PgTransactionStatus) -> Self {
        match s {
            PgTransactionStatus::Idle => Self::Idle,
            PgTransactionStatus::Transaction => Self::Transaction,
            PgTransactionStatus::Error => Self::Error,
        }
    }
}

impl From<PyTransactionStatus> for PgTransactionStatus {
    fn from(s: PyTransactionStatus) -> Self {
        match s {
            PyTransactionStatus::Idle => Self::Idle,
            PyTransactionStatus::Transaction => Self::Transaction,
            PyTransactionStatus::Error => Self::Error,
        }
    }
}

// ---------- Startup -----------------------------------------------------

/// Frontend startup message. No type-tag byte; encoded as
/// `length(4) + protocol_major(2) + protocol_minor(2) + parameters + 0x00`.
#[pyclass(name = "Startup", module = "pywire.messages", frozen, eq, hash)]
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct PyStartup {
    #[pyo3(get)]
    pub protocol_number_major: u16,
    #[pyo3(get)]
    pub protocol_number_minor: u16,
    #[pyo3(get)]
    pub parameters: std::collections::BTreeMap<String, String>,
}

impl From<PgStartup> for PyStartup {
    fn from(s: PgStartup) -> Self {
        Self {
            protocol_number_major: s.protocol_number_major,
            protocol_number_minor: s.protocol_number_minor,
            parameters: s.parameters,
        }
    }
}

#[pymethods]
impl PyStartup {
    #[new]
    #[pyo3(signature = (protocol_number_major = 3, protocol_number_minor = 0, parameters = None))]
    fn new(
        protocol_number_major: u16,
        protocol_number_minor: u16,
        parameters: Option<std::collections::BTreeMap<String, String>>,
    ) -> Self {
        Self {
            protocol_number_major,
            protocol_number_minor,
            parameters: parameters.unwrap_or_default(),
        }
    }

    fn encode<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        // pgwire's structs are `#[non_exhaustive]`, so we can't construct
        // them by field. Use the derive-new constructor and then assign.
        let mut s = PgStartup::new();
        s.protocol_number_major = self.protocol_number_major;
        s.protocol_number_minor = self.protocol_number_minor;
        s.parameters = self.parameters.clone();
        encode_to_pybytes(py, &s)
    }

    #[classmethod]
    fn decode(_cls: &Bound<'_, PyType>, data: &[u8]) -> PyResult<Self> {
        decode_from_slice::<PgStartup>(data).map(Self::from)
    }

    fn __repr__(&self) -> String {
        format!(
            "Startup(protocol_number_major={}, protocol_number_minor={}, parameters={:?})",
            self.protocol_number_major, self.protocol_number_minor, self.parameters
        )
    }
}

// ---------- Query -------------------------------------------------------

/// Simple-query frontend message (`'Q'`).
#[pyclass(name = "Query", module = "pywire.messages", frozen, eq, hash)]
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct PyQuery {
    #[pyo3(get)]
    pub query: String,
}

impl From<PgQuery> for PyQuery {
    fn from(q: PgQuery) -> Self {
        Self { query: q.query }
    }
}

#[pymethods]
impl PyQuery {
    #[new]
    fn new(query: String) -> Self {
        Self { query }
    }

    fn encode<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        let q = PgQuery::new(self.query.clone());
        encode_to_pybytes(py, &q)
    }

    #[classmethod]
    fn decode(_cls: &Bound<'_, PyType>, data: &[u8]) -> PyResult<Self> {
        decode_from_slice::<PgQuery>(data).map(Self::from)
    }

    fn __repr__(&self) -> String {
        format!("Query(query={:?})", self.query)
    }
}

// ---------- Terminate ---------------------------------------------------

/// Frontend connection-close message (`'X'`). Carries no payload.
#[pyclass(name = "Terminate", module = "pywire.messages", frozen, eq, hash)]
#[derive(Clone, Debug, Default, PartialEq, Eq, Hash)]
pub struct PyTerminate;

impl From<PgTerminate> for PyTerminate {
    fn from(_: PgTerminate) -> Self {
        Self
    }
}

#[pymethods]
impl PyTerminate {
    #[new]
    fn new() -> Self {
        Self
    }

    fn encode<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        encode_to_pybytes(py, &PgTerminate::new())
    }

    #[classmethod]
    fn decode(_cls: &Bound<'_, PyType>, data: &[u8]) -> PyResult<Self> {
        decode_from_slice::<PgTerminate>(data).map(Self::from)
    }

    fn __repr__(&self) -> String {
        "Terminate()".to_owned()
    }
}

// ---------- ReadyForQuery -----------------------------------------------

/// Backend `'Z'` message. Indicates the backend is ready for a new query
/// cycle, with the current transaction status.
#[pyclass(name = "ReadyForQuery", module = "pywire.messages", frozen, eq, hash)]
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct PyReadyForQuery {
    #[pyo3(get)]
    pub status: PyTransactionStatus,
}

impl From<PgReadyForQuery> for PyReadyForQuery {
    fn from(r: PgReadyForQuery) -> Self {
        Self {
            status: r.status.into(),
        }
    }
}

#[pymethods]
impl PyReadyForQuery {
    #[new]
    fn new(status: PyTransactionStatus) -> Self {
        Self { status }
    }

    fn encode<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        let r = PgReadyForQuery::new(self.status.into());
        encode_to_pybytes(py, &r)
    }

    #[classmethod]
    fn decode(_cls: &Bound<'_, PyType>, data: &[u8]) -> PyResult<Self> {
        decode_from_slice::<PgReadyForQuery>(data).map(Self::from)
    }

    fn __repr__(&self) -> String {
        format!("ReadyForQuery(status={:?})", self.status)
    }
}

// ---------- CommandComplete --------------------------------------------

/// Backend `'C'` message. Sent after a simple-query command finishes.
#[pyclass(name = "CommandComplete", module = "pywire.messages", frozen, eq, hash)]
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct PyCommandComplete {
    #[pyo3(get)]
    pub tag: String,
}

impl From<PgCommandComplete> for PyCommandComplete {
    fn from(c: PgCommandComplete) -> Self {
        Self { tag: c.tag }
    }
}

#[pymethods]
impl PyCommandComplete {
    #[new]
    fn new(tag: String) -> Self {
        Self { tag }
    }

    fn encode<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        let c = PgCommandComplete::new(self.tag.clone());
        encode_to_pybytes(py, &c)
    }

    #[classmethod]
    fn decode(_cls: &Bound<'_, PyType>, data: &[u8]) -> PyResult<Self> {
        decode_from_slice::<PgCommandComplete>(data).map(Self::from)
    }

    fn __repr__(&self) -> String {
        format!("CommandComplete(tag={:?})", self.tag)
    }
}

// ---------- FieldDescription + RowDescription --------------------------

/// One row of a `RowDescription` message: one column's metadata.
#[pyclass(
    name = "FieldDescription",
    module = "pywire.messages",
    frozen,
    eq,
    hash,
    from_py_object
)]
#[derive(Clone, Debug, Default, PartialEq, Eq, Hash)]
pub struct PyFieldDescription {
    #[pyo3(get)]
    pub name: String,
    #[pyo3(get)]
    pub table_id: i32,
    #[pyo3(get)]
    pub column_id: i16,
    #[pyo3(get)]
    pub type_id: u32,
    #[pyo3(get)]
    pub type_size: i16,
    #[pyo3(get)]
    pub type_modifier: i32,
    #[pyo3(get)]
    pub format_code: i16,
}

#[pymethods]
impl PyFieldDescription {
    #[new]
    #[pyo3(signature = (
        name,
        *,
        table_id = 0,
        column_id = 0,
        type_id = 0,
        type_size = 0,
        type_modifier = 0,
        format_code = 0,
    ))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        name: String,
        table_id: i32,
        column_id: i16,
        type_id: u32,
        type_size: i16,
        type_modifier: i32,
        format_code: i16,
    ) -> Self {
        Self {
            name,
            table_id,
            column_id,
            type_id,
            type_size,
            type_modifier,
            format_code,
        }
    }

    fn __repr__(&self) -> String {
        format!(
            "FieldDescription(name={:?}, type_id={}, format_code={})",
            self.name, self.type_id, self.format_code
        )
    }
}

impl From<PyFieldDescription> for PgFieldDescription {
    fn from(f: PyFieldDescription) -> Self {
        PgFieldDescription::new(
            f.name,
            f.table_id,
            f.column_id,
            f.type_id,
            f.type_size,
            f.type_modifier,
            f.format_code,
        )
    }
}

impl From<PgFieldDescription> for PyFieldDescription {
    fn from(f: PgFieldDescription) -> Self {
        Self {
            name: f.name,
            table_id: f.table_id,
            column_id: f.column_id,
            type_id: f.type_id,
            type_size: f.type_size,
            type_modifier: f.type_modifier,
            format_code: f.format_code,
        }
    }
}

/// Backend `'T'` message. Describes the columns of a result set.
#[pyclass(name = "RowDescription", module = "pywire.messages", frozen, eq, hash)]
#[derive(Clone, Debug, Default, PartialEq, Eq, Hash)]
pub struct PyRowDescription {
    #[pyo3(get)]
    pub fields: Vec<PyFieldDescription>,
}

impl From<PgRowDescription> for PyRowDescription {
    fn from(r: PgRowDescription) -> Self {
        Self {
            fields: r.fields.into_iter().map(Into::into).collect(),
        }
    }
}

#[pymethods]
impl PyRowDescription {
    #[new]
    #[pyo3(signature = (fields = None))]
    fn new(fields: Option<Vec<PyFieldDescription>>) -> Self {
        Self {
            fields: fields.unwrap_or_default(),
        }
    }

    fn encode<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        let r = PgRowDescription::new(self.fields.iter().cloned().map(Into::into).collect());
        encode_to_pybytes(py, &r)
    }

    #[classmethod]
    fn decode(_cls: &Bound<'_, PyType>, data: &[u8]) -> PyResult<Self> {
        decode_from_slice::<PgRowDescription>(data).map(Self::from)
    }

    fn __repr__(&self) -> String {
        let inner = self
            .fields
            .iter()
            .map(|f| f.__repr__())
            .collect::<Vec<_>>()
            .join(", ");
        format!("RowDescription(fields=[{inner}])")
    }
}

// ---------- DataRow ----------------------------------------------------

/// Backend `'D'` message. Carries the raw (already-encoded) payload of one
/// row. The payload format follows the format codes from the most recent
/// `RowDescription` / `Bind` message — pywire treats it as opaque bytes
/// at this layer.
#[pyclass(name = "DataRow", module = "pywire.messages", frozen, eq, hash)]
#[derive(Clone, Debug, Default, PartialEq, Eq, Hash)]
pub struct PyDataRow {
    #[pyo3(get)]
    pub field_count: i16,
    /// Raw row payload (the format-coded column values, one after another).
    pub data: Vec<u8>,
}

impl From<PgDataRow> for PyDataRow {
    fn from(d: PgDataRow) -> Self {
        Self {
            field_count: d.field_count,
            data: d.data.to_vec(),
        }
    }
}

#[pymethods]
impl PyDataRow {
    #[new]
    fn new(field_count: i16, data: &[u8]) -> Self {
        Self {
            field_count,
            data: data.to_vec(),
        }
    }

    #[getter]
    fn data<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.data)
    }

    fn encode<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        let d = PgDataRow::new(BytesMut::from(&self.data[..]), self.field_count);
        encode_to_pybytes(py, &d)
    }

    #[classmethod]
    fn decode(_cls: &Bound<'_, PyType>, data: &[u8]) -> PyResult<Self> {
        decode_from_slice::<PgDataRow>(data).map(Self::from)
    }

    fn __repr__(&self) -> String {
        format!(
            "DataRow(field_count={}, data=<{} bytes>)",
            self.field_count,
            self.data.len()
        )
    }
}

// ---------- ErrorResponse ----------------------------------------------

/// Backend `'E'` message. Carries the PostgreSQL error-field set as a list
/// of (one-byte tag, string value) pairs. For a structured view, convert
/// the fields to a [`pywire.errors.ErrorInfo`].
#[pyclass(name = "ErrorResponse", module = "pywire.messages", frozen, eq, hash)]
#[derive(Clone, Debug, Default, PartialEq, Eq, Hash)]
pub struct PyErrorResponse {
    #[pyo3(get)]
    pub fields: Vec<(u8, String)>,
}

impl From<PgErrorResponse> for PyErrorResponse {
    fn from(e: PgErrorResponse) -> Self {
        Self { fields: e.fields }
    }
}

#[pymethods]
impl PyErrorResponse {
    #[new]
    #[pyo3(signature = (fields = None))]
    fn new(fields: Option<Vec<(u8, String)>>) -> Self {
        Self {
            fields: fields.unwrap_or_default(),
        }
    }

    fn encode<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        let e = PgErrorResponse::new(self.fields.clone());
        encode_to_pybytes(py, &e)
    }

    #[classmethod]
    fn decode(_cls: &Bound<'_, PyType>, data: &[u8]) -> PyResult<Self> {
        decode_from_slice::<PgErrorResponse>(data).map(Self::from)
    }

    fn __repr__(&self) -> String {
        format!("ErrorResponse(field_count={})", self.fields.len())
    }
}

// ---------- directional, incremental decoding ---------------------------

type DecodedFrame = Option<(Py<PyAny>, usize)>;

fn decode_context(version: (u16, u16)) -> PyResult<DecodeContext> {
    let (major, minor) = version;
    ProtocolVersion::from_version_number(major, minor)
        .map(DecodeContext::new)
        .ok_or_else(|| {
            PyValueError::new_err(format!(
                "unsupported negotiated protocol version {major}.{minor}"
            ))
        })
}

/// Limit the copy into pgwire's mutable buffer to one frame. On an
/// incomplete body it needs only the header to check its size limit.
fn frame_input(data: &[u8], startup: bool) -> &[u8] {
    let offset = usize::from(!startup);
    let header_len = offset + 4;
    let Some(header) = data.get(offset..header_len) else {
        return data;
    };
    let length = u32::from_be_bytes(header.try_into().unwrap()) as usize;
    // Use saturating_add on 32-bit platforms for an invalid 0xffffffff length.
    let end = offset.saturating_add(length).max(header_len);
    if end <= data.len() {
        &data[..end]
    } else {
        let peek = if startup { 8 } else { header_len };
        &data[..data.len().min(peek)]
    }
}

/// Check the complete option list before pgwire iterates its C strings.
pub(crate) fn validate_negotiation_frame(data: &[u8]) -> PyResult<()> {
    use pgwire::messages::startup::NegotiateProtocolVersion;

    if data.first() != Some(&b'v') {
        return Ok(());
    }
    let Some(header) = data.get(1..5).and_then(|bytes| bytes.first_chunk::<4>()) else {
        return Ok(());
    };
    let length = u32::from_be_bytes(*header) as usize;
    let max_length = NegotiateProtocolVersion::max_message_length();
    if length > max_length {
        return Err(pywire_to_py_err(PgWireError::MessageTooLarge(
            max_length, length,
        )));
    }
    if data.len() <= length {
        return Ok(());
    }
    let invalid_length = || pywire_to_py_err(PgWireError::InvalidMessageLength(length));
    let frame = &data[..=length];
    let Some(count) = frame.get(9..13).and_then(|bytes| bytes.first_chunk::<4>()) else {
        return Err(invalid_length());
    };
    let options = &frame[13..];
    let option_count = u32::from_be_bytes(*count) as usize;
    if options.last().is_some_and(|&last| last != 0)
        || options.iter().filter(|&&byte| byte == 0).count() != option_count
    {
        return Err(invalid_length());
    }
    Ok(())
}

/// Untagged requests need both the length and the four-byte request code
/// for dispatch. pgwire's fixed-size SSL/GSS decoders only check the code.
pub(crate) fn startup_frame(data: &[u8]) -> PyResult<&[u8]> {
    use pgwire::messages::startup::{GssEncRequest, SslRequest};
    if let Some(header) = data.first_chunk::<4>() {
        let length = u32::from_be_bytes(*header) as usize;
        if length < 8 {
            return Err(pywire_to_py_err(PgWireError::InvalidStartupMessage));
        }
        if length > PgStartup::max_message_length() {
            return Err(pywire_to_py_err(PgWireError::MessageTooLarge(
                PgStartup::max_message_length(),
                length,
            )));
        }
        if length != 8
            && (SslRequest::is_ssl_request_packet(data)
                || GssEncRequest::is_gss_enc_request_packet(data))
        {
            return Err(pywire_to_py_err(PgWireError::InvalidMessageLength(length)));
        }
    }
    Ok(frame_input(data, true))
}

// Upstream reads the first four bytes of a 3.0 key even when a longer
// 3.2-style key is present. Reject malformed 3.0 frames instead of losing bytes.
fn check_key_length(ctx: &DecodeContext, consumed: usize, v30_length: usize) -> PyResult<()> {
    if ctx.protocol_version == ProtocolVersion::PROTOCOL3_0 && consumed != v30_length {
        Err(pywire_to_py_err(PgWireError::InvalidSecretKey))
    } else {
        Ok(())
    }
}

/// Decode one frontend packet. Return None while a complete packet is pending.
#[pyfunction]
#[pyo3(signature = (data, *, protocol_version = (3, 2), phase = "regular"), text_signature="(data, *, protocol_version=(3, 2), phase='regular')")]
fn decode_frontend(
    py: Python<'_>,
    data: &[u8],
    protocol_version: (u16, u16),
    phase: &str,
) -> PyResult<DecodedFrame> {
    use crate::messages_ext::*;
    let mut ctx = decode_context(protocol_version)?;
    let startup = match phase {
        "regular" => false,
        "startup" => true,
        _ => {
            return Err(PyValueError::new_err(
                "frontend phase must be 'regular' or 'startup'",
            ))
        }
    };
    ctx.awaiting_frontend_ssl = startup;
    ctx.awaiting_frontend_startup = startup;
    let input = if startup {
        startup_frame(data)?
    } else {
        frame_input(data, false)
    };
    let mut buf = BytesMut::from(input);
    loop {
        let Some(message) = Frontend::decode(&mut buf, &ctx).map_err(pywire_to_py_err)? else {
            return Ok(None);
        };
        let consumed = input.len() - buf.len();
        let owned = match message {
            Frontend::SslNegotiation(Negotiation::None) => {
                // pgwire only peeked at the header. Reuse the buffer for startup/cancel.
                ctx.awaiting_frontend_ssl = false;
                continue;
            }
            Frontend::SslNegotiation(Negotiation::PostgresSsl(m)) => {
                PySslRequest::from(m).into_py_any(py)
            }
            Frontend::SslNegotiation(Negotiation::PostgresGss(m)) => {
                PyGssEncRequest::from(m).into_py_any(py)
            }
            Frontend::CancelRequest(m) => {
                check_key_length(&ctx, consumed, 16)?;
                PyCancelRequest::from(m).into_py_any(py)
            }
            Frontend::PasswordMessageFamily(m) => {
                PyPasswordMessageFamily::try_from(m)?.into_py_any(py)
            }
            Frontend::Startup(m) => PyStartup::from(m).into_py_any(py),
            Frontend::Query(m) => PyQuery::from(m).into_py_any(py),
            Frontend::Parse(m) => PyParse::from(m).into_py_any(py),
            Frontend::Close(m) => PyClose::from(m).into_py_any(py),
            Frontend::Bind(m) => PyBind::from(m).into_py_any(py),
            Frontend::Describe(m) => PyDescribe::from(m).into_py_any(py),
            Frontend::Execute(m) => PyExecute::from(m).into_py_any(py),
            // pgwire includes this encoder variant; its frontend decoder never produces it.
            Frontend::PortalSuspended(m) => PyPortalSuspended::from(m).into_py_any(py), // LCOV_EXCL_LINE
            Frontend::Flush(m) => PyFlush::from(m).into_py_any(py),
            Frontend::Sync(m) => PySync::from(m).into_py_any(py),
            Frontend::Terminate(m) => PyTerminate::from(m).into_py_any(py),
            Frontend::CopyData(m) => PyCopyData::from(m).into_py_any(py),
            Frontend::CopyFail(m) => PyCopyFail::from(m).into_py_any(py),
            Frontend::CopyDone(m) => PyCopyDone::from(m).into_py_any(py),
        };
        return owned.map(|message| Some((message, consumed)));
    }
}

/// Decode one backend packet, optionally in the one-byte SSL or GSS reply phase.
#[pyfunction]
#[pyo3(signature = (data, *, protocol_version = (3, 2), phase = "regular"), text_signature="(data, *, protocol_version=(3, 2), phase='regular')")]
fn decode_backend(
    py: Python<'_>,
    data: &[u8],
    protocol_version: (u16, u16),
    phase: &str,
) -> PyResult<DecodedFrame> {
    let mut ctx = decode_context(protocol_version)?;
    let input = match phase {
        "regular" => {
            validate_negotiation_frame(data)?;
            frame_input(data, false)
        }
        "ssl" | "gss" => {
            ctx.awaiting_backend_ssl_response = phase == "ssl";
            ctx.awaiting_backend_gss_response = phase == "gss";
            &data[..data.len().min(1)]
        }
        _ => {
            return Err(PyValueError::new_err(
                "backend phase must be 'regular', 'ssl', or 'gss'",
            ))
        }
    };
    let mut buf = BytesMut::from(input);
    let Some(message) = Backend::decode(&mut buf, &ctx).map_err(pywire_to_py_err)? else {
        // pgwire also returns None for an unrecognised negotiation byte.
        if phase != "regular" && !input.is_empty() {
            return Err(pywire_to_py_err(PgWireError::InvalidMessageType(input[0])));
        }
        return Ok(None);
    };
    let consumed = input.len() - buf.len();
    if matches!(message, Backend::BackendKeyData(_)) {
        check_key_length(&ctx, consumed, 13)?;
    }
    Ok(Some((backend_to_python(py, message)?, consumed)))
}

/// Convert an already-decoded pgwire backend message to its owned Python class.
pub(crate) fn backend_to_python(py: Python<'_>, message: Backend) -> PyResult<Py<PyAny>> {
    use crate::messages_ext::*;
    match message {
        Backend::BackendKeyData(m) => PyBackendKeyData::from(m).into_py_any(py),
        Backend::Authentication(m) => PyAuthentication::from_pg(m).into_py_any(py),
        Backend::SslResponse(m) => PySslResponse::from(m).into_py_any(py),
        Backend::GssEncResponse(m) => PyGssEncResponse::from(m).into_py_any(py),
        Backend::ParameterStatus(m) => PyParameterStatus::from(m).into_py_any(py),
        Backend::NegotiateProtocolVersion(m) => PyNegotiateProtocolVersion::from(m).into_py_any(py),
        Backend::ParseComplete(m) => PyParseComplete::from(m).into_py_any(py),
        Backend::CloseComplete(m) => PyCloseComplete::from(m).into_py_any(py),
        Backend::BindComplete(m) => PyBindComplete::from(m).into_py_any(py),
        Backend::PortalSuspended(m) => PyPortalSuspended::from(m).into_py_any(py),
        Backend::CommandComplete(m) => PyCommandComplete::from(m).into_py_any(py),
        Backend::EmptyQueryResponse(m) => PyEmptyQueryResponse::from(m).into_py_any(py),
        Backend::ReadyForQuery(m) => PyReadyForQuery::from(m).into_py_any(py),
        Backend::ErrorResponse(m) => PyErrorResponse::from(m).into_py_any(py),
        Backend::NoticeResponse(m) => PyNoticeResponse::from(m).into_py_any(py),
        Backend::NotificationResponse(m) => PyNotificationResponse::from(m).into_py_any(py),
        Backend::ParameterDescription(m) => PyParameterDescription::from(m).into_py_any(py),
        Backend::RowDescription(m) => PyRowDescription::from(m).into_py_any(py),
        Backend::DataRow(m) => PyDataRow::from(m).into_py_any(py),
        Backend::NoData(m) => PyNoData::from(m).into_py_any(py),
        Backend::CopyData(m) => PyCopyData::from(m).into_py_any(py),
        Backend::CopyFail(m) => PyCopyFail::from(m).into_py_any(py),
        Backend::CopyDone(m) => PyCopyDone::from(m).into_py_any(py),
        Backend::CopyInResponse(m) => PyCopyInResponse::from(m).into_py_any(py),
        Backend::CopyOutResponse(m) => PyCopyOutResponse::from(m).into_py_any(py),
        Backend::CopyBothResponse(m) => PyCopyBothResponse::from(m).into_py_any(py),
    }
}

// ---------- module registration ----------------------------------------

/// Register `pywire.messages` as a submodule of `_pywire`.
pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let py = parent.py();
    let m = PyModule::new(py, "messages")?;

    m.add_function(wrap_pyfunction!(decode_frontend, &m)?)?;
    m.add_function(wrap_pyfunction!(decode_backend, &m)?)?;
    m.add_class::<PyTransactionStatus>()?;
    m.add_class::<PyFieldDescription>()?;
    m.add_class::<PyStartup>()?;
    m.add_class::<PyQuery>()?;
    m.add_class::<PyTerminate>()?;
    m.add_class::<PyReadyForQuery>()?;
    m.add_class::<PyCommandComplete>()?;
    m.add_class::<PyRowDescription>()?;
    m.add_class::<PyDataRow>()?;
    m.add_class::<PyErrorResponse>()?;
    crate::messages_ext::add_classes(&m)?;

    parent.add_submodule(&m)?;
    py.import("sys")?
        .getattr("modules")?
        .set_item("pywire._pywire.messages", &m)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parser_copies_only_the_header_of_a_partial_frame_or_the_first_complete_frame() {
        assert_eq!(
            frame_input(b"Q\x00\x00\x10\x00partial", false),
            b"Q\x00\x00\x10\x00"
        );
        assert_eq!(
            frame_input(b"S\x00\x00\x00\x04next", false),
            b"S\x00\x00\x00\x04"
        );
        assert_eq!(
            startup_frame(b"\x00\x00\x01\x00\x00\x03\x00\x00body")
                .unwrap()
                .len(),
            8
        );
    }

    #[test]
    fn transaction_status_round_trip() {
        for s in [
            PyTransactionStatus::Idle,
            PyTransactionStatus::Transaction,
            PyTransactionStatus::Error,
        ] {
            let pg: PgTransactionStatus = s.into();
            let back: PyTransactionStatus = pg.into();
            assert_eq!(s, back);
        }
    }

    #[test]
    fn field_description_round_trip() {
        let f = PyFieldDescription {
            name: "id".into(),
            table_id: 16384,
            column_id: 1,
            type_id: 23,
            type_size: 4,
            type_modifier: -1,
            format_code: 0,
        };
        let pg: PgFieldDescription = f.clone().into();
        let back: PyFieldDescription = pg.into();
        assert_eq!(f, back);
    }

    #[test]
    fn decode_rejects_truncated_input() {
        // Empty input is not a complete frame.
        let result: PyResult<PgQuery> = decode_from_slice(&[]);
        assert!(result.is_err());
    }
}
