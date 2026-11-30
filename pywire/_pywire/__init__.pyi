"""Native extension module built from `src/` with PyO3.

The public API lives in the pure-Python `pywire.*` modules, which re-export
these classes. Names starting with `_test_` are test hooks, not public API.
"""

import asyncio
import sys
from collections.abc import Awaitable
from os import PathLike
from typing import final

from pywire._pywire import auth as auth
from pywire._pywire import errors as errors
from pywire._pywire import messages as messages
from pywire._pywire import query as query
from pywire._pywire import types as types
from pywire.auth import AuthSource, OAuthConfig, ScramVerifierSource
from pywire.query import ExtendedQueryHandler, SimpleQueryHandler
from pywire.server import CancelHook, ErrorHook, SessionFactory, StartupHook
from pywire.session import Session

if sys.platform != "win32":
    from pywire._pywire import client as client

__all__ = [
    "SessionConnection",
    "supported_protocol_range",
    "errors",
    "messages",
    "auth",
    "query",
    "serve",
    "types",
    "_test_bind_ephemeral",
    "_test_async_sleep",
    "_test_await_python_coro",
    "_test_async_add",
]

if sys.platform != "win32":
    __all__ += ["client"]

def supported_protocol_range() -> tuple[int, int]:
    """Return the (earliest, latest) PostgreSQL protocol versions supported by pgwire."""

@final
class SessionConnection:
    """A handle for sending asynchronous messages to one authenticated client."""

    def send(
        self,
        message: messages.NoticeResponse | messages.NotificationResponse | messages.ParameterStatus,
        /,
    ) -> None:
        """Queue a message for delivery. Raises BufferError, ConnectionError, or ValueError."""

def serve(
    simple_query: SimpleQueryHandler,
    addr: str,
    *,
    auth: AuthSource | ScramVerifierSource | OAuthConfig | None = None,
    extended: ExtendedQueryHandler | None = None,
    session_factory: SessionFactory[Session] | None = None,
    auth_method: str = "cleartext",
    tls_cert: str | None = None,
    tls_key: str | None = None,
    require_tls: bool = False,
    tls_client_ca: str | None = None,
    scram_iterations: int = 4096,
    server_parameters: dict[str, str] | None = None,
    on_startup: StartupHook | None = None,
    on_cancel: CancelHook | None = None,
    on_error: ErrorHook | None = None,
    _shutdown: asyncio.Event | None = None,
    _unix_path: str | PathLike[str] | None = None,
) -> asyncio.Future[None]:
    """Bind `addr` and run the accept loop; use `pywire.server.serve` instead."""

def _test_bind_ephemeral() -> Awaitable[int]: ...
def _test_async_sleep(seconds: float) -> Awaitable[float]: ...
def _test_await_python_coro(coro: Awaitable[object]) -> Awaitable[object]: ...
def _test_async_add(a: int, b: int) -> Awaitable[int]: ...
