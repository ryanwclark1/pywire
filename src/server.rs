//! Server bootstrap: wires our Python handlers into pgwire's
//! `PgWireServerHandlers` trait and exposes `pywire.serve(...)`.
//!
//! What ships:
//!
//! - **Simple query**: `PyServerSimpleQueryHandler` implements pgwire's
//!   `SimpleQueryHandler::do_query` by delegating to our `PyQueryHandler`
//!   adapter (PR F). The Python handler returns `list[Response]`; we
//!   convert each entry to pgwire's `Response` and the server takes
//!   care of writing the frames.
//! - **Startup / auth**: trust, cleartext, SCRAM-SHA-256 (salted password
//!   or stored verifier, see `scram_verifier`), with
//!   optional TLS and SCRAM channel binding.
//! - **Extended query**: Parse/Bind/Describe/Execute route to the
//!   Python `ExtendedQueryHandler`; pgwire owns portal suspension.
//! - **Cancel**: pgwire's connection manager routes PostgreSQL cancel
//!   requests to the active Python query future.
//!
//! `pywire.serve(simple_query, addr, *, auth=None)` binds a TCP
//! listener and returns a Python awaitable that runs the accept
//! loop forever; cancel the `asyncio.Task` to stop.

use std::collections::HashMap;
use std::fmt::Debug;
use std::io;
use std::net::SocketAddr;
#[cfg(unix)]
use std::os::unix::fs::{FileTypeExt, MetadataExt};
use std::path::PathBuf;
use std::str::FromStr;
use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use futures::{Sink, SinkExt, StreamExt};
use pgwire::api::auth::cleartext::CleartextPasswordAuth;
use pgwire::api::auth::md5pass::Md5PasswordAuth;
use pgwire::api::auth::mechanism::AuthMechanismFactory;
use pgwire::api::auth::sasl::oauth::{Oauth, OauthValidator, ValidatorModuleResult};
use pgwire::api::auth::sasl::scram::ScramAuth;
use pgwire::api::auth::sasl::SaslMechanisms;
use pgwire::api::auth::{
    protocol_negotiation, save_startup_parameters_to_metadata, AuthDriver, AuthOutcome,
    AuthSource as PgAuthSource, DefaultServerParameterProvider, LoginInfo, ServerParameterProvider,
    StartupHandler,
};
use pgwire::api::cancel::DefaultCancelHandler;
use pgwire::api::query::SimpleQueryHandler as PgSimpleQueryHandler;
use pgwire::api::results::Response;
use pgwire::api::store::PortalStore;
#[cfg(unix)]
use pgwire::api::DefaultClient;
use pgwire::api::{
    ClientInfo, ClientPortalStore, ConnectionManager, PgWireConnectionState, DEFAULT_NAME,
};
use pgwire::error::{ErrorInfo, PgWireError, PgWireResult};
use pgwire::messages::response::{ErrorResponse, TransactionStatus};
use pgwire::messages::simplequery::Query;
use pgwire::messages::{Message, PgWireBackendMessage, PgWireFrontendMessage};
use pgwire::tokio::server::{
    negotiate_tls, process_error, process_message, MaybeTls, PgWireMessageServerCodec,
};
use pgwire::tokio::tokio_rustls::rustls::server::danger::ClientCertVerifier;
use pgwire::tokio::tokio_rustls::rustls::server::WebPkiClientVerifier;
use pgwire::tokio::tokio_rustls::rustls::{self, RootCertStore, ServerConfig};
use pgwire::tokio::TlsAcceptor;
use pyo3::{
    exceptions::{PyBufferError, PyConnectionError, PyValueError},
    prelude::*,
};
use pyo3_async_runtimes::tokio as pyo3_tokio;
use rustls_pki_types::{pem::PemObject, CertificateDer, PrivateKeyDer};
use tokio::net::{TcpListener, TcpStream};
#[cfg(unix)]
use tokio::net::{UnixListener, UnixStream};
use tokio::sync::{mpsc, watch};
use tokio::task::JoinSet;
use tokio::time::{sleep_until, timeout_at, Instant};
use tokio_util::codec::Framed;

use crate::auth::{PyAuthSource, PyLoginInfo};
use crate::copy::PyCopyHandler;
use crate::errors::{py_err_to_pywire, PyErrorInfo};
use crate::extended::{PyExtendedHandler, PyStatement, PythonPortals};
use crate::messages_ext::{PyNoticeResponse, PyNotificationResponse, PyParameterStatus};
use crate::query::PyQueryHandler;
use crate::scram_verifier::{
    compute_cert_signature, ScramVerifierConfig, ScramVerifierStartupHandler,
};

// ---------- SimpleQueryHandler adapter --------------------------------

/// Implements pgwire's `SimpleQueryHandler` trait by delegating to the
/// Python `PyQueryHandler`.
struct PyServerSimpleQueryHandler {
    inner: Arc<PyQueryHandler>,
    extended: Arc<PyExtendedHandler>,
}

#[async_trait]
impl PgSimpleQueryHandler for PyServerSimpleQueryHandler {
    async fn on_query<C>(&self, client: &mut C, query: Query) -> PgWireResult<()>
    where
        C: ClientInfo + ClientPortalStore + Sink<PgWireBackendMessage> + Unpin + Send + Sync,
        C::PortalStore: PortalStore,
        C::Error: Debug,
        PgWireError: From<<C as Sink<PgWireBackendMessage>>::Error>,
    {
        if !matches!(client.state(), PgWireConnectionState::ReadyForQuery) {
            return Err(PgWireError::NotReadyForQuery);
        }
        self.extended.close_portal(client, DEFAULT_NAME).await?;
        client.portal_store().rm_portal(DEFAULT_NAME);
        self.extended.close_statement(client, DEFAULT_NAME).await?;
        let result = self._on_query(client, query).await;
        if matches!(client.transaction_status(), TransactionStatus::Idle) {
            self.extended.close_all_portals(client).await?;
        }
        result
    }

    async fn do_query<C>(&self, client: &mut C, query: &str) -> PgWireResult<Vec<Response>>
    where
        C: ClientInfo + ClientPortalStore + Sink<PgWireBackendMessage> + Unpin + Send + Sync,
        C::PortalStore: PortalStore,
        C::Error: Debug,
        PgWireError: From<<C as Sink<PgWireBackendMessage>>::Error>,
    {
        let session = client.session_extensions().get::<PySession>();
        let py_responses = if let Some(session) = session {
            PyQueryHandler::do_query_on(&session.instance, query).await
        } else {
            self.inner.do_query(query).await
        }
        .map_err(|err| Python::attach(|py| py_err_to_pywire(py, err)))?;
        crate::query::check_copy_in_is_last(&py_responses)?;
        let responses: Vec<Response> = py_responses
            .into_iter()
            .map(|r| r.into_pg_for(client))
            .collect();
        if responses
            .iter()
            .any(|response| matches!(response, Response::TransactionEnd(_)))
        {
            self.extended.close_all_portals(client).await?;
        }
        Ok(responses)
    }
}

// ---------- Auth: PyAuthSource -> pgwire::AuthSource shim -------------

/// Share the Python source across connection-specific auth mechanisms.
#[derive(Debug)]
struct PyAuthSourceWrapper {
    source: Arc<PyAuthSource>,
    require_md5_salt: bool,
}

#[derive(Debug)]
pub(crate) struct PySession {
    pub(crate) instance: Py<PyAny>,
}

const SESSION_SEND_CAPACITY: usize = 64;

#[pyclass(name = "SessionConnection", module = "pywire.session", frozen)]
/// A handle for sending asynchronous messages to one authenticated client.
#[derive(Clone)]
struct PySessionConnection {
    queue: mpsc::Sender<PgWireBackendMessage>,
}

#[derive(FromPyObject)]
enum PushMessage<'py> {
    Notice(PyRef<'py, PyNoticeResponse>),
    Notification(PyRef<'py, PyNotificationResponse>),
    Parameter(PyRef<'py, PyParameterStatus>),
}

#[pymethods]
impl PySessionConnection {
    /// Queue a message for delivery.
    #[pyo3(signature = (message, /))]
    fn send(&self, message: PushMessage<'_>) -> PyResult<()> {
        let message = match message {
            PushMessage::Notice(msg) => {
                checked_push(msg.to_pg(), PgWireBackendMessage::NoticeResponse)
            }
            PushMessage::Notification(msg) => {
                checked_push(msg.to_pg(), PgWireBackendMessage::NotificationResponse)
            }
            PushMessage::Parameter(msg) => {
                checked_push(msg.to_pg(), PgWireBackendMessage::ParameterStatus)
            }
        }?;
        self.queue.try_send(message).map_err(|error| match error {
            mpsc::error::TrySendError::Full(_) => {
                PyBufferError::new_err("session send queue is full")
            }
            mpsc::error::TrySendError::Closed(_) => {
                PyConnectionError::new_err("session has closed")
            }
        })
    }
}

fn checked_push<M: Message>(
    frame: M,
    wrap: fn(M) -> PgWireBackendMessage,
) -> PyResult<PgWireBackendMessage> {
    let length = frame.message_length();
    let limit = M::max_message_length();
    if length > limit {
        return Err(PyValueError::new_err(format!(
            "push message is {length} bytes, exceeding the {limit}-byte wire limit"
        )));
    }
    Ok(wrap(frame))
}

#[async_trait]
impl PgAuthSource for PyAuthSourceWrapper {
    async fn get_password(&self, login: &LoginInfo) -> PgWireResult<pgwire::api::auth::Password> {
        let password = self.source.get_password(login).await?;
        if self.require_md5_salt && !password.salt().is_some_and(|salt| salt.len() == 4) {
            return Err(PgWireError::InvalidOptionValue(
                "MD5 authentication requires a four-byte salt".to_owned(),
            ));
        }
        Ok(password)
    }
}

#[derive(Debug)]
struct PyOAuthValidator {
    callable: Py<PyAny>,
    skip_usermapping: bool,
}

#[async_trait]
impl OauthValidator for PyOAuthValidator {
    async fn validate(
        &self,
        token: &str,
        username: &str,
        issuer: &str,
        required_scopes: &str,
    ) -> PgWireResult<ValidatorModuleResult> {
        let validation = async {
            let future = Python::attach(|py| {
                let coroutine = self
                    .callable
                    .bind(py)
                    .call_method1("validate", (token, username, issuer, required_scopes))?;
                pyo3_tokio::into_future(coroutine)
            })?;
            let result = future.await?;
            Python::attach(|py| -> PyResult<_> {
                let result = result.bind(py);
                let authorized: bool = result.getattr("authorized")?.extract()?;
                let authn_id: Option<String> = result.getattr("authn_id")?.extract()?;
                Ok(ValidatorModuleResult {
                    // pgwire 0.42 does not enforce the authenticated role mapping.
                    authorized: authorized
                        && (self.skip_usermapping || authn_id.as_deref() == Some(username)),
                    authn_id,
                    metadata: result.getattr("metadata")?.extract()?,
                })
            })
        }
        .await;
        // A callback exception can contain the bearer token.
        validation.map_err(|_| {
            PgWireError::OAuthAuthenticationFailed("OAuth token validation failed".to_owned())
        })
    }
}

// ---------- Startup authentication and connection authorization ----------

#[derive(Clone)]
pub(crate) struct StartupParameters(Arc<HashMap<String, String>>);

impl ServerParameterProvider for StartupParameters {
    fn server_parameters<C: ClientInfo>(&self, client: &C) -> Option<HashMap<String, String>> {
        let mut parameters = DefaultServerParameterProvider::default()
            .server_parameters(client)
            .unwrap_or_default();
        parameters.extend(
            self.0
                .iter()
                .map(|(key, value)| (key.clone(), value.clone())),
        );
        Some(parameters)
    }
}

#[derive(Clone)]
pub(crate) struct StartupCallbacks {
    on_startup: Option<Arc<Py<PyAny>>>,
    session_factory: Option<Arc<Py<PyAny>>>,
}

impl StartupCallbacks {
    pub(crate) async fn open<C: ClientInfo + Sync>(
        &self,
        client: &C,
        resources: &Arc<PythonPortals>,
    ) -> PgWireResult<()> {
        if let Some(hook) = &self.on_startup {
            let login = PyLoginInfo::from_pg(&LoginInfo::from_client_info(client));
            let result = call_hook(hook, (login,))
                .await
                .map_err(|error| Python::attach(|py| py_err_to_pywire(py, error)))?;
            if !Python::attach(|py| result.is_none(py)) {
                return Err(PgWireError::UserError(Box::new(ErrorInfo::new(
                    "FATAL".into(),
                    "28000".into(),
                    "on_startup must return None".into(),
                ))));
            }
        }
        if let Some(factory) = &self.session_factory {
            initialize_python_session(client, factory, resources).await?;
        }
        Ok(())
    }
}

async fn call_hook(
    hook: &Py<PyAny>,
    args: impl for<'py> pyo3::call::PyCallArgs<'py> + Send,
) -> PyResult<Py<PyAny>> {
    let future = Python::attach(|py| pyo3_tokio::into_future(hook.bind(py).call1(args)?))?;
    future.await
}

/// Top-level startup handler held inside `PyServerHandlers`. We can't
/// `dyn StartupHandler` because the trait's `on_startup` is generic
/// over the connection type, so instead we hand-roll the runtime
/// dispatch with a tagged enum and an explicit `StartupHandler` impl.
struct PyStartupHandler {
    inner: PyStartupInner,
    require_tls: bool,
    callbacks: StartupCallbacks,
    resources: Arc<PythonPortals>,
}

enum PyStartupInner {
    Standard {
        driver: AuthDriver<StartupParameters>,
        mechanism: Option<Box<dyn AuthMechanismFactory>>,
    },
    ScramVerifier(Box<ScramVerifierStartupHandler>),
}

#[async_trait]
impl StartupHandler for PyStartupHandler {
    async fn on_startup<C>(
        &self,
        client: &mut C,
        message: PgWireFrontendMessage,
    ) -> PgWireResult<()>
    where
        C: ClientInfo + Sink<PgWireBackendMessage> + Unpin + Send + Sync,
        C::Error: Debug,
        PgWireError: From<<C as Sink<PgWireBackendMessage>>::Error>,
    {
        self.handle_startup(client, message).await.map_err(|error| {
            // pgwire can return to query processing after a nonfatal error.
            // A failed startup must close the connection.
            let mut info = pgwire::error::ErrorInfo::from(error);
            info.severity = pgwire::error::SEVERITY_FATAL.to_owned();
            if let Some(severity) = &mut info.severity_nonlocalized {
                severity.clone_from(&info.severity);
            }
            PgWireError::UserError(Box::new(info))
        })
    }
}

impl PyStartupHandler {
    async fn handle_startup<C>(
        &self,
        client: &mut C,
        message: PgWireFrontendMessage,
    ) -> PgWireResult<()>
    where
        C: ClientInfo + Sink<PgWireBackendMessage> + Unpin + Send + Sync,
        C::Error: Debug,
        PgWireError: From<<C as Sink<PgWireBackendMessage>>::Error>,
    {
        if self.require_tls
            && matches!(message, PgWireFrontendMessage::Startup(_))
            && !client.is_secure()
        {
            return Err(PgWireError::UserError(Box::new(
                pgwire::error::ErrorInfo::new(
                    "FATAL".to_owned(),
                    "28000".to_owned(),
                    "TLS is required".to_owned(),
                ),
            )));
        }
        match &self.inner {
            PyStartupInner::Standard { driver, mechanism } => {
                let outcome = match message {
                    PgWireFrontendMessage::Startup(startup) => {
                        protocol_negotiation(client, &startup).await?;
                        save_startup_parameters_to_metadata(client, &startup);
                        if let Some(mechanism) = mechanism {
                            driver
                                .begin_authentication(client, mechanism.create())
                                .await?
                        } else {
                            AuthOutcome::Authenticated {
                                identity: None,
                                final_message: None,
                            }
                        }
                    }
                    PgWireFrontendMessage::PasswordMessageFamily(response)
                        if mechanism.is_some() =>
                    {
                        driver.advance_authentication(client, response).await?
                    }
                    _ => {
                        return Err(PgWireError::UserError(Box::new(
                            pgwire::error::ErrorInfo::new(
                                "FATAL".to_owned(),
                                "08P01".to_owned(),
                                "unexpected message during startup".to_owned(),
                            ),
                        )));
                    }
                };
                if let AuthOutcome::Authenticated { final_message, .. } = outcome {
                    self.callbacks.open(client, &self.resources).await?;
                    driver
                        .complete_authentication(client, final_message)
                        .await?;
                }
                Ok(())
            }
            PyStartupInner::ScramVerifier(h) => h.on_startup(client, message).await,
        }?;
        if matches!(client.state(), PgWireConnectionState::ReadyForQuery)
            && client
                .session_extensions()
                .get::<Arc<PythonPortals>>()
                .is_none()
        {
            client.session_extensions().insert(self.resources.clone());
        }
        Ok(())
    }
}

/// Complete per-connection Python authorization before publishing startup success.
async fn initialize_python_session<C: ClientInfo + Sync>(
    client: &C,
    factory: &Arc<Py<PyAny>>,
    resources: &Arc<PythonPortals>,
) -> PgWireResult<()> {
    let login = LoginInfo::from_client_info(client);
    let py_login = PyLoginInfo::from_pg(&login);
    let future = Python::attach(|py| -> PyResult<_> {
        let factory = factory.bind(py);
        let coroutine = match factory.getattr_opt("open_with_connection")? {
            Some(open) => {
                // The socket installs this handle before dispatching startup.
                let connection = client
                    .session_extensions()
                    .get::<PySessionConnection>()
                    .expect("session connection missing"); // LCOV_EXCL_LINE
                open.call1((py_login, connection.as_ref().clone()))?
            }
            None => factory.call_method1("open", (py_login,))?,
        };
        pyo3_tokio::into_future(coroutine)
    })
    .map_err(|error| Python::attach(|py| py_err_to_pywire(py, error)))?;
    let instance = future
        .await
        .map_err(|error| Python::attach(|py| py_err_to_pywire(py, error)))?;
    resources.set_session(Python::attach(|py| instance.clone_ref(py)));
    client.session_extensions().insert(PySession { instance });
    Ok(())
}

// ---------- PgWireServerHandlers --------------------------------------

struct PyServerHandlers {
    simple_query: Arc<PyServerSimpleQueryHandler>,
    startup: Arc<PyStartupHandler>,
    extended_query: Arc<PyExtendedHandler>,
    cancel: Arc<DefaultCancelHandler>,
    manager: Arc<ConnectionManager>,
    on_cancel: Option<Arc<Py<PyAny>>>,
    on_error: Option<Arc<Py<PyAny>>>,
    copy: Arc<PyCopyHandler>,
}

async fn apply_error_hook<C: ClientInfo>(
    hook: &Py<PyAny>,
    client: &C,
    error: PgWireError,
) -> PgWireError {
    let login = PyLoginInfo::from_pg(&LoginInfo::from_client_info(client));
    let mut snapshot = PyErrorInfo::from(ErrorInfo::from(error));
    let outcome = call_hook(hook, (login, snapshot.clone()))
        .await
        .and_then(|result| Python::attach(|py| result.extract::<Option<String>>(py)));
    match outcome {
        Ok(Some(text))
            if !text.contains('\0') && {
                // Keep the other fields and terminators within the wire limit.
                let overhead = ErrorResponse::from(ErrorInfo::from(snapshot.clone()))
                    .message_length()
                    - snapshot.message.len();
                text.len() <= ErrorResponse::max_message_length().saturating_sub(overhead)
            } =>
        {
            snapshot.message = text;
        }
        Ok(_) => {}
        Err(e) => Python::attach(|py| e.write_unraisable(py, Some(hook.bind(py)))),
    }
    PgWireError::UserError(Box::new(ErrorInfo::from(snapshot)))
}

async fn serve_connection(
    accepted: AcceptedSocket,
    tls: Option<TlsAcceptor>,
    handlers: &PyServerHandlers,
) -> io::Result<()> {
    let deadline = Instant::now() + Duration::from_secs(60);
    let mut socket: Framed<MaybeTls, PgWireMessageServerCodec<PyStatement>> = match accepted {
        AcceptedSocket::Tcp(socket) => {
            let negotiated = timeout_at(deadline, negotiate_tls(socket, tls))
                .await
                .unwrap_or(Ok(None))?;
            let Some(socket) = negotiated else {
                return Ok(());
            };
            socket
        }
        #[cfg(unix)]
        AcceptedSocket::Unix(socket) => {
            let addr = SocketAddr::from(([127, 0, 0, 1], 0));
            let codec = PgWireMessageServerCodec::new(DefaultClient::new(addr, false));
            let mut socket = Framed::new(MaybeTls::Unix(socket), codec);
            socket.set_state(PgWireConnectionState::AwaitingStartup);
            socket
        }
    };

    let (queue, mut pushed) = mpsc::channel(SESSION_SEND_CAPACITY);
    socket
        .session_extensions()
        .insert(PySessionConnection { queue });
    loop {
        let state = socket.state();
        let starting = matches!(
            state,
            PgWireConnectionState::AwaitingStartup
                | PgWireConnectionState::AuthenticationInProgress
        );
        // The same task owns all wire writes. Pushes take place between
        // protocol handlers, after startup and outside COPY exchanges.
        let incoming = tokio::select! {
            _ = sleep_until(deadline), if starting => break,
            outgoing = pushed.recv(), if matches!(state, PgWireConnectionState::ReadyForQuery) => {
                let Some(outgoing) = outgoing else { unreachable!("socket owns a sender") }; // LCOV_EXCL_LINE
                socket.send(outgoing).await?;
                continue;
            }
            incoming = socket.next() => incoming,
        };
        let Some(Ok(message)) = incoming else { break };
        if matches!(message, PgWireFrontendMessage::Terminate(_)) {
            break;
        }
        let extended_exchange = match state {
            PgWireConnectionState::CopyInProgress(is_extended) => is_extended,
            _ => message.is_extended_query(),
        };
        if let (Some(hook), PgWireFrontendMessage::CancelRequest(request)) =
            (&handlers.on_cancel, &message)
        {
            // Perform the exact default routing before the observer. Close the
            // dedicated cancel socket before running any Python user code.
            let matched = handlers
                .manager
                .cancel(request.pid, &request.secret_key)
                .await;
            let closed = socket.close().await;
            drop(socket);
            if matched {
                if let Err(e) = call_hook(hook, (request.pid,)).await {
                    Python::attach(|py| e.write_unraisable(py, Some(hook.bind(py))));
                }
            }
            return closed;
        }
        let is_cancel = matches!(message, PgWireFrontendMessage::CancelRequest(_));
        if let Err(error) = process_message(
            message,
            &mut socket,
            handlers.startup.clone(),
            handlers.simple_query.clone(),
            handlers.extended_query.clone(),
            handlers.copy.clone(),
            handlers.cancel.clone(),
        )
        .await
        {
            let fatal = starting || error.is_fatal();
            let error = if let Some(hook) = &handlers.on_error {
                apply_error_hook(hook, &socket, error).await
            } else {
                error
            };
            if fatal {
                let info = ErrorInfo::from(error);
                socket
                    .send(PgWireBackendMessage::ErrorResponse(info.into()))
                    .await?;
                socket.close().await?;
                break;
            }
            process_error(&mut socket, error, extended_exchange).await?;
        }
        if is_cancel {
            break;
        }
    }
    Ok(())
}

#[derive(Clone, Copy)]
enum AuthMethod {
    Trust,
    Cleartext,
    Md5,
    OAuth,
    Scram,
    ScramVerifier,
}

struct HandlerConfig {
    simple_query: Arc<PyServerSimpleQueryHandler>,
    extended_query: Arc<PyExtendedHandler>,
    auth: Option<Arc<PyAuthSource>>,
    oauth: Option<Arc<Oauth>>,
    auth_method: AuthMethod,
    manager: Arc<ConnectionManager>,
    require_tls: bool,
    scram_iterations: usize,
    tls_certificate_pem: Option<Arc<Vec<u8>>>,
    callbacks: StartupCallbacks,
    on_cancel: Option<Arc<Py<PyAny>>>,
    on_error: Option<Arc<Py<PyAny>>>,
    scram_verifier: Option<Arc<ScramVerifierConfig>>,
    parameters: StartupParameters,
}

impl HandlerConfig {
    fn build(&self, resources: Arc<PythonPortals>) -> PgWireResult<PyServerHandlers> {
        let standard = |mechanism| PyStartupInner::Standard {
            driver: AuthDriver::new(self.parameters.clone())
                .with_connection_manager(self.manager.clone()),
            mechanism,
        };
        let startup = match self.auth_method {
            AuthMethod::Trust => standard(None),
            AuthMethod::Cleartext => {
                let auth = self.auth.as_ref().expect("validated auth configuration");
                standard(Some(Box::new(CleartextPasswordAuth::new(Arc::new(
                    PyAuthSourceWrapper {
                        source: auth.clone(),
                        require_md5_salt: false,
                    },
                )))))
            }
            AuthMethod::Md5 => {
                let auth = self.auth.as_ref().expect("validated auth configuration");
                standard(Some(Box::new(Md5PasswordAuth::new(Arc::new(
                    PyAuthSourceWrapper {
                        source: auth.clone(),
                        require_md5_salt: true,
                    },
                )))))
            }
            AuthMethod::OAuth => {
                let oauth = self.oauth.as_ref().expect("validated OAuth configuration");
                standard(Some(Box::new(SaslMechanisms::new(vec![oauth.clone()]))))
            }
            AuthMethod::Scram => {
                let auth = self.auth.as_ref().expect("validated auth configuration");
                let mut scram = ScramAuth::new(Arc::new(PyAuthSourceWrapper {
                    source: auth.clone(),
                    require_md5_salt: false,
                }));
                scram.set_iterations(self.scram_iterations);
                if let Some(certificate) = &self.tls_certificate_pem {
                    scram.configure_certificate(certificate)?;
                } // LCOV_EXCL_LINE - closing region emitted separately by llvm-cov
                standard(Some(Box::new(SaslMechanisms::new(vec![Arc::new(scram)]))))
            }
            AuthMethod::ScramVerifier => {
                let config = self
                    .scram_verifier
                    .as_ref()
                    .expect("validated auth configuration");
                PyStartupInner::ScramVerifier(Box::new(ScramVerifierStartupHandler::new(
                    config.clone(),
                    self.manager.clone(),
                    self.parameters.clone(),
                    self.callbacks.clone(),
                    resources.clone(),
                )))
            }
        };
        Ok(PyServerHandlers {
            simple_query: self.simple_query.clone(),
            startup: Arc::new(PyStartupHandler {
                inner: startup,
                require_tls: self.require_tls,
                callbacks: self.callbacks.clone(),
                resources,
            }),
            extended_query: self.extended_query.clone(),
            cancel: Arc::new(DefaultCancelHandler::new(self.manager.clone())),
            manager: self.manager.clone(),
            on_cancel: self.on_cancel.clone(),
            on_error: self.on_error.clone(),
            copy: Arc::new(PyCopyHandler),
        })
    }
}

/// Build a rustls verifier that requires a client certificate chaining to
/// one of the PEM certificates in `ca_path` (mutual TLS).
fn load_client_verifier(ca_path: &str) -> PyResult<Arc<dyn ClientCertVerifier>> {
    let value_error = |error: String| pyo3::exceptions::PyValueError::new_err(error);
    let mut roots = RootCertStore::empty();
    for certificate in CertificateDer::pem_file_iter(ca_path).map_err(|error| {
        pyo3::exceptions::PyOSError::new_err(format!("read TLS client CA {ca_path:?}: {error}"))
    })? {
        let certificate = certificate.map_err(|error| value_error(error.to_string()))?;
        roots
            .add(certificate)
            .map_err(|error| value_error(error.to_string()))?;
    }
    #[allow(deprecated)] // pgwire uses the ring backend; rustls deprecated ring::default_provider
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    WebPkiClientVerifier::builder_with_provider(Arc::new(roots), provider)
        .build()
        .map_err(|error| value_error(format!("TLS client CA {ca_path:?}: {error}")))
}

fn load_tls(
    cert_path: &str,
    key_path: &str,
    client_ca_path: Option<&str>,
) -> PyResult<(TlsAcceptor, Arc<Vec<u8>>)> {
    let certificate_pem = std::fs::read(cert_path).map_err(|error| {
        pyo3::exceptions::PyOSError::new_err(format!("read TLS certificate {cert_path:?}: {error}"))
    })?;
    let certificates = CertificateDer::pem_file_iter(cert_path)
        // Opening only fails if the file vanished since the read above.
        .map_err(|error| pyo3::exceptions::PyValueError::new_err(error.to_string()))? // LCOV_EXCL_LINE
        .collect::<Result<Vec<_>, _>>()
        .map_err(|error| pyo3::exceptions::PyValueError::new_err(error.to_string()))?;
    let key_pem = std::fs::read(key_path).map_err(|error| {
        pyo3::exceptions::PyOSError::new_err(format!("read TLS key {key_path:?}: {error}"))
    })?;
    let key = PrivateKeyDer::from_pem_slice(&key_pem)
        .map_err(|error| pyo3::exceptions::PyValueError::new_err(error.to_string()))?;
    #[allow(deprecated)] // pgwire uses the ring backend; rustls deprecated ring::default_provider
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let builder = ServerConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .expect("ring supports default TLS protocol versions");
    let builder = match client_ca_path {
        Some(path) => builder.with_client_cert_verifier(load_client_verifier(path)?),
        None => builder.with_no_client_auth(),
    };
    let mut config = builder
        .with_single_cert(certificates, key)
        .map_err(|error| pyo3::exceptions::PyValueError::new_err(error.to_string()))?;
    config.alpn_protocols = vec![b"postgresql".to_vec()];
    Ok((
        TlsAcceptor::from(Arc::new(config)),
        Arc::new(certificate_pem),
    ))
}

// ---------- Python entry point ----------------------------------------

enum ListenAddress {
    Tcp(SocketAddr),
    #[cfg(unix)]
    Unix(PathBuf),
}

enum ServerListener {
    Tcp(TcpListener),
    #[cfg(unix)]
    Unix {
        listener: UnixListener,
        _socket_file: UnixSocketFile,
    },
}

enum AcceptedSocket {
    Tcp(TcpStream),
    #[cfg(unix)]
    Unix(UnixStream),
}

#[cfg(unix)]
struct UnixSocketFile {
    path: PathBuf,
    device: u64,
    inode: u64,
}

#[cfg(unix)]
impl UnixSocketFile {
    fn capture(path: PathBuf) -> std::io::Result<Self> {
        let info = std::fs::symlink_metadata(&path)?;
        if !info.file_type().is_socket() {
            return Err(std::io::Error::other("bound Unix socket path was replaced"));
        }
        Ok(Self {
            path,
            device: info.dev(),
            inode: info.ino(),
        })
    }
}

#[cfg(unix)]
impl Drop for UnixSocketFile {
    fn drop(&mut self) {
        let owns_path = std::fs::symlink_metadata(&self.path).is_ok_and(|info| {
            info.file_type().is_socket() && info.dev() == self.device && info.ino() == self.inode
        });
        if owns_path {
            let _ = std::fs::remove_file(&self.path);
        }
    }
}

impl ServerListener {
    async fn bind(addr: ListenAddress) -> PyResult<Self> {
        match addr {
            ListenAddress::Tcp(addr) => {
                TcpListener::bind(addr).await.map(Self::Tcp).map_err(|err| {
                    pyo3::exceptions::PyOSError::new_err(format!("bind {addr} failed: {err}"))
                })
            }
            #[cfg(unix)]
            ListenAddress::Unix(path) => {
                let bind_error = |err| {
                    pyo3::exceptions::PyOSError::new_err(format!(
                        "bind {} failed: {err}",
                        path.display()
                    ))
                };
                let cleanup_path = std::path::absolute(&path).map_err(bind_error)?;
                let listener = UnixListener::bind(&path).map_err(bind_error)?;
                let socket_file = UnixSocketFile::capture(cleanup_path).map_err(bind_error)?;
                Ok(Self::Unix {
                    listener,
                    _socket_file: socket_file,
                })
            }
        }
    }

    async fn accept(&self) -> std::io::Result<AcceptedSocket> {
        match self {
            Self::Tcp(listener) => listener
                .accept()
                .await
                .map(|(sock, _)| AcceptedSocket::Tcp(sock)),
            #[cfg(unix)]
            Self::Unix { listener, .. } => listener
                .accept()
                .await
                .map(|(sock, _)| AcceptedSocket::Unix(sock)),
        }
    }
}

/// Bind a listener on `addr` and run the pywire server.
///
/// `simple_query` is an instance of a `pywire.query.SimpleQueryHandler`
/// subclass. `auth` is an optional instance of a
/// `pywire.auth.AuthSource` subclass; when supplied, the server runs
/// PostgreSQL's cleartext-password authentication flow and calls the
/// subclass's `get_password` to look up the reference password.
/// When omitted, the server accepts every connection.
///
/// Returns a Python awaitable that runs the accept loop forever;
/// cancel via `asyncio.Task.cancel` to stop.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
#[pyo3(signature = (simple_query, addr, *, auth = None, extended = None, session_factory = None, auth_method = "cleartext", tls_cert = None, tls_key = None, require_tls = false, tls_client_ca = None, scram_iterations = 4096, server_parameters = None, on_startup = None, on_cancel = None, on_error = None, _shutdown = None, _unix_path = None))]
fn serve<'py>(
    py: Python<'py>,
    simple_query: Bound<'py, PyAny>,
    addr: String,
    auth: Option<Bound<'py, PyAny>>,
    extended: Option<Bound<'py, PyAny>>,
    session_factory: Option<Bound<'py, PyAny>>,
    auth_method: &str,
    tls_cert: Option<String>,
    tls_key: Option<String>,
    require_tls: bool,
    tls_client_ca: Option<String>,
    scram_iterations: usize,
    server_parameters: Option<HashMap<String, String>>,
    on_startup: Option<Py<PyAny>>,
    on_cancel: Option<Py<PyAny>>,
    on_error: Option<Py<PyAny>>,
    _shutdown: Option<Py<PyAny>>,
    _unix_path: Option<PathBuf>,
) -> PyResult<Bound<'py, PyAny>> {
    let socket_addr = if let Some(_path) = _unix_path {
        if require_tls || tls_cert.is_some() || tls_key.is_some() || tls_client_ca.is_some() {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "TLS is unavailable for Unix-domain sockets",
            ));
        }
        #[cfg(not(unix))]
        return Err(pyo3::exceptions::PyNotImplementedError::new_err(
            "Unix-domain listeners are unavailable on this platform",
        ));
        #[cfg(unix)]
        ListenAddress::Unix(_path)
    } else {
        ListenAddress::Tcp(SocketAddr::from_str(&addr).map_err(|e| {
            pyo3::exceptions::PyValueError::new_err(format!("invalid address {addr:?}: {e}"))
        })?)
    };

    let auth_method = match (auth.is_some(), auth_method) {
        (false, "cleartext" | "trust") => AuthMethod::Trust,
        (true, "cleartext") => AuthMethod::Cleartext,
        (true, "md5") => AuthMethod::Md5,
        (true, "oauth") => AuthMethod::OAuth,
        (true, "scram-sha-256" | "scram") => AuthMethod::Scram,
        (true, "scram-sha-256-verifier") => AuthMethod::ScramVerifier,
        (true, "trust") => AuthMethod::Trust,
        (false, "md5") => {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "MD5 authentication requires auth=AuthSource",
            ));
        }
        (false, "oauth") => {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "OAuth authentication requires auth=OAuthConfig",
            ));
        }
        (false, "scram-sha-256" | "scram") => {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "SCRAM authentication requires auth=AuthSource",
            ));
        }
        (false, "scram-sha-256-verifier") => {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "SCRAM verifier authentication requires auth=ScramVerifierSource",
            ));
        }
        (_, value) => {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "unsupported auth_method {value:?}"
            )));
        }
    };
    let oauth_requires_tls = matches!(auth_method, AuthMethod::OAuth);
    if oauth_requires_tls && (tls_cert.is_none() || tls_key.is_none()) {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "OAuth authentication requires TLS with a certificate and key",
        ));
    }
    let require_tls = require_tls || oauth_requires_tls;
    if scram_iterations < 4096 {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "scram_iterations must be at least 4096",
        ));
    }
    let parameters = server_parameters.unwrap_or_default();
    if parameters
        .iter()
        .any(|(key, value)| key.contains('\0') || value.contains('\0'))
    {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "server parameters cannot contain NUL",
        ));
    }
    let (tls_acceptor, tls_certificate_pem) = match (tls_cert, tls_key) {
        (Some(cert), Some(key)) => {
            let (acceptor, pem) = load_tls(&cert, &key, tls_client_ca.as_deref())?;
            (Some(acceptor), Some(pem))
        }
        (None, None) if tls_client_ca.is_some() => {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "tls_client_ca requires tls_cert and tls_key",
            ));
        }
        (None, None) if !require_tls => (None, None),
        (None, None) => {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "require_tls=True requires tls_cert and tls_key",
            ));
        }
        _ => {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "tls_cert and tls_key must be supplied together",
            ));
        }
    };
    let auth = auth.map(Bound::unbind);
    let oauth = match (auth_method, &auth) {
        (AuthMethod::OAuth, Some(config)) => {
            let config = config.bind(py);
            let skip_usermapping = config.getattr("skip_usermapping")?.extract()?;
            let validator = PyOAuthValidator {
                callable: config.getattr("validator")?.unbind(),
                skip_usermapping,
            };
            Some(Arc::new(
                Oauth::new(
                    config.getattr("issuer")?.extract()?,
                    config.getattr("scope")?.extract()?,
                    Arc::new(validator),
                )
                .with_skip_usermapping(skip_usermapping),
            ))
        }
        _ => None,
    };
    let scram_verifier = match (auth_method, &auth) {
        (AuthMethod::ScramVerifier, Some(source)) => Some(Arc::new(ScramVerifierConfig {
            source: Arc::new(source.clone_ref(py)),
            certificate: tls_certificate_pem
                .as_deref()
                .map(|pem| compute_cert_signature(pem).map(Arc::new))
                .transpose()
                // `load_tls` already parsed and validated the PEM certificate above.
                .map_err(|error| pyo3::exceptions::PyValueError::new_err(error.to_string()))?, // LCOV_EXCL_LINE
            mock_secret: rand::random(),
            mock_iterations: u32::try_from(scram_iterations).unwrap_or(u32::MAX),
        })),
        _ => None,
    };
    let simple = Arc::new(PyQueryHandler::new(simple_query.unbind()));
    let extended = Arc::new(PyExtendedHandler::new(extended.map(Bound::unbind)));
    let manager = Arc::new(ConnectionManager::new());
    let config = Arc::new(HandlerConfig {
        simple_query: Arc::new(PyServerSimpleQueryHandler {
            inner: simple.clone(),
            extended: extended.clone(),
        }),
        extended_query: extended,
        auth: auth.map(|value| Arc::new(PyAuthSource::new(value))),
        oauth,
        auth_method,
        manager,
        require_tls,
        scram_iterations,
        tls_certificate_pem,
        callbacks: StartupCallbacks {
            session_factory: session_factory.map(|value| Arc::new(value.unbind())),
            on_startup: on_startup.map(Arc::new),
        },
        on_cancel: on_cancel.map(Arc::new),
        on_error: on_error.map(Arc::new),
        scram_verifier,
        parameters: StartupParameters(Arc::new(parameters)),
    });

    // Capture the caller's asyncio task locals (event loop) so spawned
    // per-connection tasks can re-enter Python and `await` user
    // coroutines without "no running event loop" panics.
    let task_locals = pyo3_tokio::get_current_locals(py)?;

    pyo3_tokio::future_into_py(py, async move {
        let listener = ServerListener::bind(socket_addr).await?;
        let shutdown = async {
            if let Some(event) = _shutdown {
                let future = Python::attach(|py| {
                    pyo3_async_runtimes::into_future_with_locals(
                        &task_locals,
                        event.bind(py).call_method0("wait")?,
                    )
                })?;
                future.await?;
            } else {
                std::future::pending::<()>().await;
            }
            Ok::<(), PyErr>(())
        };
        tokio::pin!(shutdown);
        let (stop_connections, _) = watch::channel(false);
        let mut connections = JoinSet::new();
        loop {
            // Defensive: accept-loop IO failures (e.g. fd exhaustion)
            // surface as a Python OSError. Marked LCOV_EXCL_LINE because
            // reliably triggering a mid-listen accept failure from a
            // test isn't worth the contortion.
            let sock = tokio::select! {
                result = &mut shutdown => {
                    result?;
                    break;
                }
                result = listener.accept() => result.map_err(|e|
                    pyo3::exceptions::PyOSError::new_err(format!("accept failed: {e}")))?, // LCOV_EXCL_LINE
                _ = connections.join_next(), if !connections.is_empty() => continue,
            };
            let locals = task_locals.clone();
            let resources = Arc::new(PythonPortals::new(locals.clone()));
            let handlers = config
                .build(resources.clone())
                // Fails only if SCRAM channel binding can't hash the TLS
                // certificate's signature algorithm (none of the fixtures).
                .map_err(|error| pyo3::exceptions::PyRuntimeError::new_err(error.to_string()))?; // LCOV_EXCL_LINE
            let tls_acceptor = tls_acceptor.clone();
            let mut stop = stop_connections.subscribe();
            connections.spawn(async move {
                let _ = pyo3_tokio::scope(locals, async move {
                    tokio::select! {
                        _ = async {
                            let _ = stop.changed().await;
                            // Keep polling the socket until an in-flight protocol
                            // Close has finished and removed its resource entry.
                            let _closing = resources.closing.lock().await;
                        } => {},
                        _ = serve_connection(sock, tls_acceptor, &handlers) => {},
                    }
                    resources.cleanup().await;
                })
                .await;
            });
        }
        drop(listener);
        stop_connections.send_replace(true);
        while connections.join_next().await.is_some() {}
        Ok::<(), PyErr>(())
    })
}

/// Bind and immediately release a TCP listener on an ephemeral port.
/// Returns the chosen port. Used by integration-test fixtures to learn
/// a free port before starting `serve()` on it.
#[pyfunction]
fn _test_bind_ephemeral(py: Python<'_>) -> PyResult<Bound<'_, PyAny>> {
    pyo3_tokio::future_into_py(py, async move {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            // Test helper: binding 127.0.0.1:0 does not fail in practice.
            .map_err(|e| pyo3::exceptions::PyOSError::new_err(format!("bind failed: {e}")))?; // LCOV_EXCL_LINE
        let port = listener
            .local_addr()
            .map_err(|e| pyo3::exceptions::PyOSError::new_err(e.to_string()))? // LCOV_EXCL_LINE
            .port();
        Ok(port)
    })
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    parent.add_class::<PySessionConnection>()?;
    parent.add_function(wrap_pyfunction!(serve, parent)?)?;
    parent.add_function(wrap_pyfunction!(_test_bind_ephemeral, parent)?)?;
    Ok(())
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;

    #[test]
    fn cleanup_guard_captures_socket_files_only() {
        let ordinary_file = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("Cargo.toml");
        assert_eq!(
            UnixSocketFile::capture(ordinary_file)
                .err()
                .map(|error| error.kind()),
            Some(std::io::ErrorKind::Other)
        );
    }
}
