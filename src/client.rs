//! Async pgwire client transport and query handlers. Every Python-visible result owns its data.

use std::collections::{BTreeMap, VecDeque};
use std::pin::Pin;
use std::sync::{Arc, RwLock};
use std::task::{Context, Poll};

use async_trait::async_trait;
use bytes::{Buf, Bytes, BytesMut};
use futures::future::{poll_fn, BoxFuture};
use futures::{Sink, SinkExt, Stream, StreamExt};
use pgwire::api::client::auth::{DefaultStartupHandler, StartupHandler};
use pgwire::api::client::query::{
    DescribeTarget, ExecuteResult, ExtendedQueryClient, ExtendedQueryHandler,
};
use pgwire::api::client::{ClientInfo, Config, ServerInformation};
use pgwire::api::results::{FieldInfo, Tag};
use pgwire::error::{
    ErrorInfo, PgWireClientError as ClientError, PgWireClientResult as ClientResult, PgWireError,
    PgWireResult,
};
use pgwire::messages::cancel::CancelRequest;
use pgwire::messages::data::{DataRow, ParameterDescription, RowDescription};
use pgwire::messages::extendedquery::{Bind, Close, Describe, Execute, Flush, Parse, Sync};
use pgwire::messages::response::{
    CommandComplete, ErrorResponse, ReadyForQuery, TransactionStatus,
};
use pgwire::messages::simplequery::Query;
use pgwire::messages::startup::{Authentication, BackendKeyData, SecretKey};
use pgwire::messages::terminate::Terminate;
use pgwire::messages::{
    DecodeContext, PgWireBackendMessage as Backend, PgWireFrontendMessage as Frontend,
    ProtocolVersion,
};
use pgwire::tokio::client::PgWireClient;
use pgwire::tokio::tokio_rustls::rustls::{self, ClientConfig, RootCertStore};
use pgwire::tokio::TlsConnector;
use postgres_types::Type;
use pyo3::exceptions::{PyConnectionError, PyEOFError, PyValueError};
use pyo3::prelude::*;
use pyo3_async_runtimes::tokio::future_into_py;
use rustls_pki_types::CertificateDer;
use tokio::sync::Mutex;

use crate::errors::{pywire_to_py_err, AuthError, Error, PyErrorInfo};
use crate::messages::{PyFieldDescription, PyTransactionStatus};
use crate::messages_ext::PyNotificationResponse;

const NOTIFICATION_CAPACITY: usize = 256;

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
        _msg: ReadyForQuery,
    ) -> ClientResult<ServerInformation>
    where
        C: ClientInfo + Sink<Frontend> + Unpin + Send,
        ClientError: From<<C as Sink<Frontend>>::Error>,
    {
        // A server that accepts the request as a regular startup completes the
        // handshake here. The cancel caller rejects that outcome as a protocol error.
        Ok(ServerInformation::default())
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
    notifications: VecDeque<PyNotificationResponse>,
    dropped_notifications: u64,
}

struct Session {
    client: PgWireClient,
    remote_error: Option<Box<ErrorInfo>>,
    ready: bool,
    info: Arc<RwLock<Snapshot>>,
}

// The upstream extended-query helper drains errors internally. Observe the actual
// messages so EOF or a decoder error during that drain cannot make the socket reusable.
impl Session {
    fn poll_message(&mut self, cx: &mut Context<'_>) -> Poll<Option<PgWireResult<Backend>>> {
        if self.remote_error.as_deref().is_some_and(fatal) {
            return Poll::Ready(None);
        }
        let next = Pin::new(&mut self.client).poll_next(cx);
        match &next {
            Poll::Ready(Some(Ok(Backend::ErrorResponse(error)))) => {
                self.remote_error = Some(Box::new(ErrorResponse::new(error.fields.clone()).into()));
                self.ready = false;
            }
            Poll::Ready(Some(Ok(Backend::ReadyForQuery(ready)))) => {
                self.ready = true;
                self.client.set_transaction_status(ready.status);
            }
            Poll::Ready(Some(Ok(Backend::ParameterStatus(param)))) => {
                self.client
                    .set_server_parameter(param.name.clone(), param.value.clone());
            }
            _ => {}
        }
        next
    }
}

impl Stream for Session {
    type Item = PgWireResult<Backend>;

    fn poll_next(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        // Give other tasks a chance to run even when the socket stays readable.
        for _ in 0..32 {
            match self.poll_message(cx) {
                Poll::Ready(Some(Ok(Backend::NotificationResponse(notification)))) => {
                    let mut info = self.info.write().unwrap();
                    if info.notifications.len() == NOTIFICATION_CAPACITY {
                        let _ = info.notifications.pop_front();
                        info.dropped_notifications = info.dropped_notifications.saturating_add(1);
                    }
                    info.notifications.push_back(notification.into());
                }
                message => return message,
            }
        }
        cx.waker().wake_by_ref();
        Poll::Pending
    }
}

fn fatal(error: &ErrorInfo) -> bool {
    error.is_fatal()
        || matches!(
            error.severity_nonlocalized.as_deref(),
            Some("FATAL" | "PANIC")
        )
}

impl Sink<Frontend> for Session {
    type Error = PgWireError;
    fn poll_ready(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<PgWireResult<()>> {
        Pin::new(&mut self.client).poll_ready(cx)
    }
    fn start_send(mut self: Pin<&mut Self>, message: Frontend) -> PgWireResult<()> {
        Pin::new(&mut self.client).start_send(message)
    }
    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<PgWireResult<()>> {
        Pin::new(&mut self.client).poll_flush(cx)
    }
    fn poll_close(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<PgWireResult<()>> {
        Pin::new(&mut self.client).poll_close(cx)
    }
}

impl ClientInfo for Session {
    fn config(&self) -> &Config {
        self.client.config()
    }
    fn server_parameters(&self) -> &BTreeMap<String, String> {
        self.client.server_parameters()
    }
    fn set_server_parameter(&mut self, name: String, value: String) {
        self.client.set_server_parameter(name, value);
    }
    fn process_id(&self) -> i32 {
        self.client.process_id()
    }
    fn secret_key(&self) -> &SecretKey {
        self.client.secret_key()
    }
    fn protocol_version(&self) -> ProtocolVersion {
        self.client.protocol_version()
    }
    fn set_protocol_version(&mut self, version: ProtocolVersion) {
        self.client.set_protocol_version(version);
    }
    fn transaction_status(&self) -> TransactionStatus {
        self.client.transaction_status()
    }
    fn set_transaction_status(&mut self, status: TransactionStatus) {
        self.client.set_transaction_status(status);
    }
}

impl Session {
    fn extended_query<'a>(
        &'a mut self,
        handler: &'a mut Extended,
    ) -> ExtendedQueryClient<'a, Self, Extended> {
        ExtendedQueryClient::new(self, handler)
    }

    async fn drain_after_error(&mut self) -> ClientResult<()> {
        while !self.ready && self.next().await.transpose()?.is_some() {}
        Ok(())
    }

    async fn finish_empty_execution(&mut self) -> ClientResult<()> {
        self.send(Frontend::Sync(Sync::new())).await?;
        while let Some(message) = self.next().await {
            match message? {
                Backend::ReadyForQuery(_) => return Ok(()),
                Backend::ErrorResponse(error) => {
                    self.drain_after_error().await?;
                    return Err(ErrorInfo::from(error).into());
                }
                Backend::ParameterStatus(_) | Backend::NoticeResponse(_) => {}
                other => return Err(ClientError::UnexpectedMessage(Box::new(other))),
            }
        }
        Err(ClientError::UnexpectedEOF)
    }

    async fn simple_query(&mut self, sql: String) -> ClientResult<Vec<ResultSet>> {
        self.send(Frontend::Query(Query::new(sql))).await?;
        let mut results = Vec::new();
        let mut fields = Vec::new();
        let mut rows = Vec::new();
        while let Some(message) = self.next().await {
            match message? {
                Backend::ReadyForQuery(_) => return Ok(results),
                Backend::ErrorResponse(error) => {
                    // Preserve the diagnostic in run(), including when the peer closes
                    // or the drain fails before ReadyForQuery.
                    self.drain_after_error().await?;
                    return Err(ErrorInfo::from(error).into());
                }
                Backend::RowDescription(schema) => {
                    fields = schema.fields.into_iter().map(Into::into).collect();
                }
                Backend::DataRow(data) => rows.push(row(data)?),
                Backend::CommandComplete(command) => results.push((
                    Some(command.tag),
                    std::mem::take(&mut fields),
                    std::mem::take(&mut rows),
                )),
                Backend::EmptyQueryResponse(_) => results.push((None, vec![], vec![])),
                Backend::ParameterStatus(_) | Backend::NoticeResponse(_) => {}
                other => return Err(ClientError::UnexpectedMessage(Box::new(other))),
            }
        }
        Err(ClientError::UnexpectedEOF)
    }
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
        F: for<'a> FnOnce(&'a mut Session) -> BoxFuture<'a, ClientResult<T>> + Send + 'static,
    {
        let socket = self.socket.clone();
        future_into_py(py, async move {
            let mut slot = socket.lock().await;
            // Taking ownership makes cancellation while acquiring the lock harmless.
            // Once I/O starts, a dropped future closes the socket at any await point.
            let mut session = slot
                .take()
                .ok_or_else(|| PyConnectionError::new_err("connection is closed"))?;
            session.ready = false;
            let mut result = op(&mut session).await;
            let reusable = match session.remote_error.take() {
                Some(info) => {
                    // Raw receive delivers the ErrorResponse to the caller, who owns
                    // the rest of the exchange. High-level operations must finish it.
                    let reusable = !fatal(&info) && (result.is_ok() || session.ready);
                    result = result.map_err(|_| ClientError::RemoteError(info));
                    reusable
                }
                None => result.is_ok(),
            };
            if reusable {
                {
                    let mut info = session.info.write().unwrap();
                    info.status = session.transaction_status().into();
                    info.parameters.clone_from(session.server_parameters());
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

    fn drain_notifications(&self) -> (Vec<PyNotificationResponse>, u64) {
        let mut info = self.info.write().unwrap();
        let notifications = info.notifications.drain(..).collect();
        let dropped = std::mem::take(&mut info.dropped_notifications);
        (notifications, dropped)
    }

    fn simple_query<'py>(&self, py: Python<'py>, sql: String) -> PyResult<Bound<'py, PyAny>> {
        self.run(py, move |c| {
            Box::pin(async move { c.simple_query(sql).await })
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
                    .await;
                let (rows, suspended) = match output {
                    Ok(ExecuteResult::Complete(rows)) => (rows, false),
                    Ok(ExecuteResult::Suspended(rows)) => (rows, true),
                    // pgwire 0.42.3 returns this before closing the extended cycle.
                    Err(ClientError::UnexpectedMessage(message))
                        if matches!(*message, Backend::EmptyQueryResponse(_)) =>
                    {
                        c.finish_empty_execution().await?;
                        (Vec::new(), false)
                    }
                    Err(error) => return Err(error),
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
                let msg = poll_fn(|cx| c.poll_message(cx))
                    .await
                    .ok_or(ClientError::UnexpectedEOF)??;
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
                    .send(Frontend::Terminate(Terminate::new()))
                    .await
                    .map_err(pywire_to_py_err)?;
                session.close().await.map_err(pywire_to_py_err)?;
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
    #[allow(deprecated)] // pgwire uses the ring backend; rustls deprecated ring::default_provider
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let tls = TlsConnector::from(Arc::new(
        ClientConfig::builder_with_provider(provider)
            .with_safe_default_protocol_versions()
            .expect("ring supports default TLS protocol versions")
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
            notifications: VecDeque::new(),
            dropped_notifications: 0,
        }));
        let session = Session {
            client,
            remote_error: None,
            ready: false,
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_inconsistent_data_row_lengths() {
        // An incomplete length prefix, a short value and an unexpected trailing
        // value must never be exposed as a complete Python result tuple.
        for (count, data) in [(1, &b"\0"[..]), (1, &b"\0\0\0\x02a"[..]), (0, &b"x"[..])] {
            assert!(row(DataRow::new(BytesMut::from(data), count)).is_err());
        }
    }
    #[tokio::test]
    async fn query_transport_forwards_startup_and_protocol_information() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        use tokio::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let peer = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.unwrap();
            let n = stream.read_u32().await.unwrap() as usize;
            let mut startup = vec![0; n - 4];
            stream.read_exact(&mut startup).await.unwrap();
            let mut response = BytesMut::new();
            Backend::Authentication(Authentication::Ok)
                .encode(&mut response)
                .unwrap();
            Backend::BackendKeyData(BackendKeyData::new(704, SecretKey::I32(42)))
                .encode(&mut response)
                .unwrap();
            Backend::ReadyForQuery(ReadyForQuery::new(TransactionStatus::Idle))
                .encode(&mut response)
                .unwrap();
            stream.write_all(&response).await.unwrap();
        });
        let config = format!("host=127.0.0.1 port={port} user=tester sslmode=disable")
            .parse()
            .unwrap();
        let client = PgWireClient::connect(Arc::new(config), DefaultStartupHandler::new(), None)
            .await
            .unwrap();
        let mut session = Session {
            client,
            remote_error: None,
            ready: false,
            info: Arc::new(RwLock::new(Snapshot {
                status: PyTransactionStatus::Idle,
                parameters: BTreeMap::new(),
                cancel: None,
                notifications: VecDeque::new(),
                dropped_notifications: 0,
            })),
        };
        assert_eq!(session.config().get_ports(), &[port]);
        assert_eq!(session.process_id(), 704);
        assert!(session.secret_key().eq_value(&SecretKey::I32(42)));
        session.set_protocol_version(ProtocolVersion::PROTOCOL3_0);
        assert_eq!(session.protocol_version(), ProtocolVersion::PROTOCOL3_0);
        session.set_server_parameter("timezone".into(), "UTC".into());
        assert_eq!(session.server_parameters()["timezone"], "UTC");
        peer.await.unwrap();
    }
}
