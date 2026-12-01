# Server lifecycle

## Starting

`pywire.server.serve(...)` is a coroutine that binds the address and accepts
connections until it is cancelled. Each connection runs as its own task on
pywire's Tokio runtime, and your async handlers run on the asyncio loop that
awaited `serve`.

```python
import asyncio

from pywire import server


async def main() -> None:
    task = asyncio.create_task(server.serve(handler, "0.0.0.0:5433"))
    ...
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
```

`serve` raises immediately for configuration mistakes: `ValueError` for a
bad address, an unknown `auth_method` or unreadable PEM data, and `OSError`
for missing certificate files or a port already in use.

### Unix-domain sockets

On Unix platforms, pass a filesystem address as `UnixSocket(path)`. For
example, a server listening on `/tmp/pywire/.s.PGSQL.5433` accepts
`psql -h /tmp/pywire -p 5433` in PostgreSQL's usual socket naming scheme.
Create the parent directory before starting the server. The server refuses
to replace an existing path. It checks the socket's identity before
removing it on shutdown. Use a directory you control and leave the socket
path under the server's exclusive control until shutdown finishes. A Unix
listener raises `ValueError` if given TLS configuration and
`NotImplementedError` on Windows. pgwire reports the placeholder
`127.0.0.1` as `LoginInfo.host` on Unix sockets. It carries no peer identity.
Use an absolute path in processes that change the working directory during
server startup.

## Stopping

Cancelling the task stops accepting connections, then **waits** for the
async cleanup of every connection's statements and portals (your
`close_statement` and `close_portal` callbacks) before it re-raises
`CancelledError`. Cancelling it again does not cut that cleanup short, so
keep those callbacks quick. Session `close()` runs as each connection is
released.

## From synchronous code

`pywire.sync.serve_forever(handler, addr, **options)` runs `serve` in a
fresh event loop with the same options, and returns on Ctrl-C:

```python
--8<-- "examples/sync_server.py"
```

## Cancel requests

PostgreSQL clients cancel a running query by opening a second connection and
sending a `CancelRequest` with the key from `BackendKeyData`. pywire handles
this for you. For simple and extended queries, pywire asks asyncio to cancel
the active `do_query` task and sends the client `57014 query_canceled`.
Cancellation is cooperative and Python cleanup may finish after the wire
error arrives. Handlers that hold resources should release them in `finally`
blocks.

## Startup, cancellation and error hooks

Pass optional async callbacks to `serve` or `serve_forever`. Each callback
receives owned values. The callbacks can run concurrently for different clients.

| Keyword | Called when | Return |
| --- | --- | --- |
| `on_startup` | Credentials have been verified, or trust authentication has accepted the login. Receives `LoginInfo` before session creation and the startup success messages. | Return `None` to continue. Any other return value denies login. Raise a `UserError` to reject startup with a specific message. The server sends its SQLSTATE as a fatal login error. |
| `on_cancel` | The connection manager matched the supplied PID and key and routed the PostgreSQL cancel request. Receives only the matched backend PID, including when that backend was idle. | Return `None`. The server closes the dedicated cancel socket before awaiting the callback. |
| `on_error` | A startup, query, or COPY handler propagates an error to the socket driver. Receives `LoginInfo` and the structured `ErrorInfo`. Startup failures can carry an unverified login name. | Return `None` to observe the error or return a string to replace its primary message. Severity, SQLSTATE, detail, hint and protocol recovery follow the original error. |

```python
from pywire.auth import LoginInfo
from pywire.errors import ErrorInfo, UserError

async def authorize(login: LoginInfo) -> None:
    if login.database != "analytics":
        raise UserError(ErrorInfo("ERROR", "42501", "database access denied"))

async def describe_error(login: LoginInfo, error: ErrorInfo) -> str | None:
    if error.code == "XX000":
        return "The query could not be completed."
    return None
```

Supply the functions as `on_startup=authorize` and `on_error=describe_error`.
A replacement message containing a NUL byte or exceeding the wire length limit
leaves the original message in place. Exceptions from error and cancel observers
are reported through Python's `sys.unraisablehook`. Handler-produced ordinary
response frames and transport disconnects bypass the error hook.
