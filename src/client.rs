//! Async pgwire client transport and query handlers. Every Python-visible result owns its data.

use std::collections::BTreeMap;
use std::sync::{Arc, RwLock};

use async_trait::async_trait;
use bytes::{Buf, Bytes, BytesMut};
use futures::future::BoxFuture;
use futures::{Sink, SinkExt, Stream, StreamExt};
use pgwire::api::client::auth::{DefaultStartupHandler, StartupHandler};
use pgwire::api::client::query::{
    DescribeTarget, ExecuteResult, ExtendedQueryHandler, SimpleQueryHandler,
};
use pgwire::api::client::{ClientInfo, Config, ServerInformation};
use pgwire::api::results::{FieldInfo, Tag};
use pgwire::error::{
    PgWireClientError as ClientError, PgWireClientResult as ClientResult, PgWireError, PgWireResult,
};
use pgwire::messages::cancel::CancelRequest;
use pgwire::messages::data::{DataRow, ParameterDescription, RowDescription};
use pgwire::messages::extendedquery::{Bind, Close, Describe, Execute, Flush, Parse, Sync};
use pgwire::messages::response::{CommandComplete, EmptyQueryResponse, ReadyForQuery};
use pgwire::messages::simplequery::Query;
use pgwire::messages::startup::{Authentication, BackendKeyData, SecretKey};
use pgwire::messages::terminate::Terminate;
use pgwire::messages::{
    DecodeContext, PgWireBackendMessage as Backend, PgWireFrontendMessage as Frontend,
};
use pgwire::tokio::client::PgWireClient;
use pgwire::tokio::tokio_rustls::rustls::{ClientConfig, RootCertStore};
use pgwire::tokio::TlsConnector;
use postgres_types::Type;
use pyo3::exceptions::{PyConnectionError, PyEOFError, PyValueError};
use pyo3::prelude::*;
use pyo3_async_runtimes::tokio::future_into_py;
use rustls_pki_types::CertificateDer;
use tokio::sync::Mutex;

use crate::errors::{pywire_to_py_err, AuthError, Error, PyErrorInfo};
use crate::messages::{PyFieldDescription, PyTransactionStatus};

// Vec<u8> is exposed as Python bytes by PyO3.
type Row = Vec<Option<Vec<u8>>>;
type Description = (Vec<u32>, Vec<PyFieldDescription>);
type ResultSet = (Option<String>, Vec<PyFieldDescription>, Vec<Row>);

fn row(message: DataRow) -> ClientResult<Row> {
    let mut data = message.data;
    let mut values = Vec::new();
    for _ in 0..message.field_count {
        let len = data
            .try_get_i32()
            .map_err(|_| PgWireError::InvalidMessageLength(data.len()))?;
        match len {
            -1 => values.push(None),
            n if n >= 0 && n as usize <= data.len() => {
                values.push(Some(data.split_to(n as usize).to_vec()))
            }
            _ => return Err(PgWireError::InvalidMessageLength(data.len()).into()),
        }
    }
    if !data.is_empty() || message.field_count < 0 {
        return Err(PgWireError::InvalidMessageLength(data.len()).into());
    }
    Ok(values)
}

fn client_error(error: ClientError) -> PyErr {
    match error {
        ClientError::PgWireError(err) => pywire_to_py_err(err),
        ClientError::IoError(err) => err.into(),
        ClientError::RemoteError(info) => Python::attach(|py| {
            let exc = py
                .import("pywire.client")
                .and_then(|m| m.getattr("DatabaseError"))
                .and_then(|cls| cls.call1((PyErrorInfo::from(*info),)));
            exc.map_or_else(|err| err, PyErr::from_value)
        }),
        ClientError::UnexpectedEOF => PyEOFError::new_err("PostgreSQL connection closed"),
        ClientError::InvalidConfig(_)
        | ClientError::UnknownConfig(_)
        | ClientError::InvalidUtf8ConfigValue(_) => PyValueError::new_err(error.to_string()),
        ClientError::UnsupportedSASLAuthMethods(_) | ClientError::ScramError(_) => {
            AuthError::new_err(error.to_string())
        }
        _ => Error::new_err(error.to_string()),
    }
}

struct OwnedBackend(Backend);

impl<'py> IntoPyObject<'py> for OwnedBackend {
    type Target = PyAny;
    type Output = Bound<'py, PyAny>;
    type Error = PyErr;

    fn into_pyobject(self, py: Python<'py>) -> PyResult<Self::Output> {
        crate::messages::backend_to_python(py, self.0).map(|msg| msg.into_bound(py))
    }
}

#[derive(Default)]
struct Simple {
    fields: Vec<PyFieldDescription>,
    rows: Vec<Row>,
    results: Vec<ResultSet>,
}

#[async_trait]
impl SimpleQueryHandler for Simple {
    type QueryResponse = ResultSet;
    async fn simple_query<C>(&mut self, client: &mut C, query: &str) -> ClientResult<()>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        client
            .send(Frontend::Query(Query::new(query.to_owned())))
            .await?;
        Ok(())
    }

    async fn on_row_description<C>(
        &mut self,
        _client: &mut C,
        message: RowDescription,
    ) -> ClientResult<()>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        self.fields = message.fields.into_iter().map(Into::into).collect();
        Ok(())
    }

    async fn on_data_row<C>(&mut self, _client: &mut C, message: DataRow) -> ClientResult<()>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        self.rows.push(row(message)?);
        Ok(())
    }

    async fn on_command_complete<C>(
        &mut self,
        _client: &mut C,
        message: CommandComplete,
    ) -> ClientResult<()>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        self.results.push((
            Some(message.tag),
            std::mem::take(&mut self.fields),
            std::mem::take(&mut self.rows),
        ));
        Ok(())
    }

    async fn on_empty_query<C>(
        &mut self,
        _client: &mut C,
        _message: EmptyQueryResponse,
    ) -> ClientResult<()>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        self.results.push((None, vec![], vec![]));
        Ok(())
    }

    async fn on_ready_for_query<C>(
        &mut self,
        _client: &mut C,
        _message: ReadyForQuery,
    ) -> ClientResult<Vec<Self::QueryResponse>>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        Ok(std::mem::take(&mut self.results))
    }
}

// pgwire's default callbacks map unknown OIDs to UNKNOWN or discard them.
// Retain wire metadata before the higher-level extended-query responses perform that conversion.
#[derive(Default)]
struct Extended {
    description: Description,
    parameter_formats: Vec<i16>,
    tag: Option<String>,
}

#[async_trait]
impl ExtendedQueryHandler for Extended {
    type QueryResponse = Row;
    async fn parse<C>(&mut self, client: &mut C, message: Parse) -> ClientResult<()>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        client.send(Frontend::Parse(message)).await?;
        Ok(())
    }

    async fn bind<C>(&mut self, client: &mut C, mut message: Bind) -> ClientResult<()>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        message.parameter_format_codes = std::mem::take(&mut self.parameter_formats);
        client.send(Frontend::Bind(message)).await?;
        Ok(())
    }

    async fn execute<C>(&mut self, client: &mut C, message: Execute) -> ClientResult<()>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        client.send(Frontend::Execute(message)).await?;
        Ok(())
    }

    async fn describe<C>(&mut self, client: &mut C, message: Describe) -> ClientResult<()>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        client.send(Frontend::Describe(message)).await?;
        Ok(())
    }

    async fn close<C>(&mut self, client: &mut C, message: Close) -> ClientResult<()>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        client.send(Frontend::Close(message)).await?;
        Ok(())
    }

    async fn sync<C>(&mut self, client: &mut C, message: Sync) -> ClientResult<()>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        client.send(Frontend::Sync(message)).await?;
        Ok(())
    }

    async fn flush<C>(&mut self, client: &mut C, message: Flush) -> ClientResult<()>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        client.send(Frontend::Flush(message)).await?;
        Ok(())
    }

    async fn on_parameter_description(
        &mut self,
        message: ParameterDescription,
    ) -> ClientResult<Vec<Type>> {
        self.description.0 = message.types;
        Ok(vec![])
    }

    async fn on_row_description(
        &mut self,
        message: RowDescription,
    ) -> ClientResult<Vec<FieldInfo>> {
        self.description.1 = message.fields.into_iter().map(Into::into).collect();
        Ok(vec![])
    }

    async fn on_data_row(&mut self, message: DataRow) -> ClientResult<Row> {
        row(message)
    }

    async fn on_command_complete(&mut self, message: CommandComplete) -> ClientResult<Tag> {
        let tag = message.tag.parse()?;
        self.tag = Some(message.tag);
        Ok(tag)
    }

    async fn on_portal_suspended(&mut self) -> ClientResult<()> {
        Ok(())
    }
}

// PgWireClient::cancel borrows the live socket while a query needs it mutably.
// Drive the same pgwire TCP/Unix/TLS connection path and replace startup with CancelRequest.
struct CancelStartup(i32, SecretKey);

#[async_trait]
impl StartupHandler for CancelStartup {
    async fn startup<C>(&mut self, client: &mut C) -> ClientResult<()>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        client
            .send(Frontend::CancelRequest(CancelRequest::new(
                self.0,
                self.1.clone(),
            )))
            .await?;
        client.close().await?;
        Ok(())
    }
    async fn on_authentication<C>(
        &mut self,
        _client: &mut C,
        msg: Authentication,
    ) -> ClientResult<()>
    where
        C: ClientInfo + Stream<Item = PgWireResult<Backend>> + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        Err(ClientError::UnexpectedMessage(Box::new(
            Backend::Authentication(msg),
        )))
    }

    async fn on_backend_key<C>(&mut self, _client: &mut C, msg: BackendKeyData) -> ClientResult<()>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        Err(ClientError::UnexpectedMessage(Box::new(
            Backend::BackendKeyData(msg),
        )))
    }

    async fn on_ready_for_query<C>(
        &mut self,
        _client: &mut C,
        msg: ReadyForQuery,
    ) -> ClientResult<ServerInformation>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        Err(ClientError::UnexpectedMessage(Box::new(
            Backend::ReadyForQuery(msg),
        )))
    }
}

#[derive(Clone)]
struct Cancel {
    config: Arc<Config>,
    tls: Option<TlsConnector>,
    pid: i32,
    key: SecretKey,
}

struct Snapshot {
    status: PyTransactionStatus,
    parameters: BTreeMap<String, String>,
    cancel: Option<Cancel>,
}

struct Session {
    client: PgWireClient,
    info: Arc<RwLock<Snapshot>>,
}

impl Drop for Session {
    fn drop(&mut self) {
        self.info.write().unwrap().cancel = None;
    }
}

#[pyclass(module = "pywire._pywire.client", frozen)]
struct Transport {
    socket: Arc<Mutex<Option<Session>>>,
    info: Arc<RwLock<Snapshot>>,
    #[pyo3(get)]
    protocol_version: (u16, u16),
}

impl Transport {
    fn run<'py, T, F>(&self, py: Python<'py>, op: F) -> PyResult<Bound<'py, PyAny>>
    where
        T: for<'a> IntoPyObject<'a> + Send + 'static,
        F: for<'a> FnOnce(&'a mut PgWireClient) -> BoxFuture<'a, ClientResult<T>> + Send + 'static,
    {
        let socket = self.socket.clone();
        future_into_py(py, async move {
            let mut slot = socket.lock().await;
            // Taking ownership makes cancellation while acquiring the lock harmless.
            // Once I/O starts, a dropped future closes the socket at any await point.
            let mut session = slot
                .take()
                .ok_or_else(|| PyConnectionError::new_err("connection is closed"))?;
            let result = op(&mut session.client).await;
            if result.is_ok() || matches!(result, Err(ClientError::RemoteError(_))) {
                {
                    let mut info = session.info.write().unwrap();
                    info.status = session.client.transaction_status().into();
                    info.parameters
                        .clone_from(session.client.server_parameters());
                }
                *slot = Some(session);
            }
            result.map_err(client_error)
        })
    }
}

#[pymethods]
impl Transport {
    #[getter]
    fn transaction_status(&self) -> PyTransactionStatus {
        self.info.read().unwrap().status
    }

    #[getter]
    fn server_parameters(&self) -> BTreeMap<String, String> {
        self.info.read().unwrap().parameters.clone()
    }

    fn simple_query<'py>(&self, py: Python<'py>, sql: String) -> PyResult<Bound<'py, PyAny>> {
        self.run(py, move |c| {
            Box::pin(async move { c.simple_query(Simple::default(), &sql).await })
        })
    }

    #[pyo3(signature = (sql, name, parameter_types))]
    fn prepare<'py>(
        &self,
        py: Python<'py>,
        sql: String,
        name: Option<String>,
        parameter_types: Vec<u32>,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.run(py, move |c| {
            Box::pin(async move {
                let mut handler = Extended::default();
                c.extended_query(&mut handler)
                    .prepare(name.as_deref(), &sql, &parameter_types)
                    .await?;
                Ok(handler.description)
            })
        })
    }

    #[pyo3(signature = (statement, parameters, portal, parameter_formats, result_formats))]
    fn bind<'py>(
        &self,
        py: Python<'py>,
        statement: Option<String>,
        parameters: Vec<Option<Vec<u8>>>,
        portal: Option<String>,
        parameter_formats: Vec<i16>,
        result_formats: Vec<i16>,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.run(py, move |c| {
            Box::pin(async move {
                let mut handler = Extended {
                    parameter_formats,
                    ..Default::default()
                };
                let params = parameters.into_iter().map(|p| p.map(Bytes::from)).collect();
                c.extended_query(&mut handler)
                    .bind(
                        portal.as_deref(),
                        statement.as_deref(),
                        params,
                        result_formats,
                    )
                    .await
            })
        })
    }

    #[pyo3(signature = (portal, max_rows))]
    fn execute<'py>(
        &self,
        py: Python<'py>,
        portal: Option<String>,
        max_rows: i32,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.run(py, move |c| {
            Box::pin(async move {
                let mut handler = Extended::default();
                let output = c
                    .extended_query(&mut handler)
                    .execute(portal.as_deref(), max_rows)
                    .await?;
                let (rows, suspended) = match output {
                    ExecuteResult::Complete(rows) => (rows, false),
                    ExecuteResult::Suspended(rows) => (rows, true),
                };
                Ok((handler.tag, rows, suspended))
            })
        })
    }

    #[pyo3(signature = (portal, name))]
    fn describe<'py>(
        &self,
        py: Python<'py>,
        portal: bool,
        name: Option<String>,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.run(py, move |c| {
            Box::pin(async move {
                let mut handler = Extended::default();
                c.extended_query(&mut handler)
                    .describe(target(portal, name.as_deref()))
                    .await?;
                Ok(handler.description)
            })
        })
    }

    #[pyo3(signature = (portal, name))]
    fn close_target<'py>(
        &self,
        py: Python<'py>,
        portal: bool,
        name: Option<String>,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.run(py, move |c| {
            Box::pin(async move {
                c.extended_query(&mut Extended::default())
                    .close(target(portal, name.as_deref()))
                    .await
            })
        })
    }

    fn send<'py>(&self, py: Python<'py>, frame: &[u8]) -> PyResult<Bound<'py, PyAny>> {
        let mut data = BytesMut::from(frame);
        let mut ctx = DecodeContext::default();
        ctx.awaiting_frontend_ssl = false;
        ctx.awaiting_frontend_startup = false;
        let msg = Frontend::decode(&mut data, &ctx)
            .map_err(pywire_to_py_err)?
            .filter(|_| data.is_empty())
            .ok_or_else(|| PyValueError::new_err("expected one complete frontend message"))?;
        self.run(py, move |c| {
            Box::pin(async move {
                c.send(msg).await?;
                Ok(())
            })
        })
    }

    fn receive<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        self.run(py, |c| {
            Box::pin(async move {
                let msg = c.next().await.ok_or(ClientError::UnexpectedEOF)??;
                match &msg {
                    Backend::ParameterStatus(s) => {
                        c.set_server_parameter(s.name.clone(), s.value.clone())
                    }
                    Backend::ReadyForQuery(r) => c.set_transaction_status(r.status),
                    _ => {}
                }
                Ok(OwnedBackend(msg))
            })
        })
    }

    fn cancel<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let cancel = self
            .info
            .read()
            .unwrap()
            .cancel
            .clone()
            .ok_or_else(|| PyConnectionError::new_err("connection is closed"))?;
        future_into_py(py, async move {
            match PgWireClient::connect(
                cancel.config,
                CancelStartup(cancel.pid, cancel.key),
                cancel.tls,
            )
            .await
            {
                Err(ClientError::UnexpectedEOF) => Ok(()), // cancel connections close with no reply
                Err(err) => Err(client_error(err)),
                Ok(_) => Err(Error::new_err("unexpected startup reply on cancel socket")),
            }
        })
    }

    fn close<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let socket = self.socket.clone();
        future_into_py(py, async move {
            if let Some(mut session) = socket.lock().await.take() {
                session
                    .client
                    .send(Frontend::Terminate(Terminate::new()))
                    .await
                    .map_err(pywire_to_py_err)?;
                session.client.close().await.map_err(pywire_to_py_err)?;
            }
            Ok(())
        })
    }
}

fn target(portal: bool, name: Option<&str>) -> DescribeTarget<'_> {
    if portal {
        DescribeTarget::Portal(name)
    } else {
        DescribeTarget::Statement(name)
    }
}

#[pyfunction]
fn connect<'py>(py: Python<'py>, dsn: &str, roots: Vec<Vec<u8>>) -> PyResult<Bound<'py, PyAny>> {
    let mut config: Config = dsn.parse().map_err(client_error)?;
    // These enum types are private upstream. Compare parsed values through their public accessors.
    let direct: Config = "sslnegotiation=direct".parse().map_err(client_error)?;
    if config.get_ssl_negotiation() == direct.get_ssl_negotiation() {
        return Err(PyValueError::new_err(
            "direct TLS negotiation is unsupported by pgwire 0.42.3; use sslnegotiation=postgres",
        ));
    }
    if let Some(ip) = config.get_hostaddrs().first().copied() {
        // pgwire verifies the first hostname. Provide a fallback for hostaddr-only DSNs.
        config.host(ip.to_string());
    }
    let mut store = RootCertStore::empty();
    for der in roots {
        store
            .add(CertificateDer::from(der))
            .map_err(|err| PyValueError::new_err(err.to_string()))?;
    }
    let tls = TlsConnector::from(Arc::new(
        ClientConfig::builder()
            .with_root_certificates(store)
            .with_no_client_auth(),
    ));
    let config = Arc::new(config);
    future_into_py(py, async move {
        let client = PgWireClient::connect(
            config.clone(),
            DefaultStartupHandler::new(),
            Some(tls.clone()),
        )
        .await
        .map_err(client_error)?;
        let protocol_version = client.protocol_version().version_number();
        let pid = client.process_id();
        let key = client.secret_key().clone();
        let info = Arc::new(RwLock::new(Snapshot {
            status: client.transaction_status().into(),
            parameters: client.server_parameters().clone(),
            cancel: Some(Cancel {
                config,
                tls: Some(tls),
                pid,
                key,
            }),
        }));
        let session = Session {
            client,
            info: info.clone(),
        };
        Ok(Transport {
            socket: Arc::new(Mutex::new(Some(session))),
            info,
            protocol_version,
        })
    })
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let py = parent.py();
    let module = PyModule::new(py, "client")?;
    module.add_class::<Transport>()?;
    module.add_function(wrap_pyfunction!(connect, &module)?)?;
    parent.add_submodule(&module)?;
    py.import("sys")?
        .getattr("modules")?
        .set_item("pywire._pywire.client", module)?;
    Ok(())
}
