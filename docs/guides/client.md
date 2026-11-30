# PostgreSQL client

`pywire.client` connects an asyncio application to a PostgreSQL server using pgwire's native client. On Linux and macOS, pass a libpq-style key/value DSN or PostgreSQL URL. Use the returned connection as an async context manager to terminate the session on exit.

```python
from pywire.client import connect

async def read_greeting() -> str:
    async with await connect("host=localhost user=app dbname=mydb sslmode=require") as conn:
        (result,) = await conn.simple_query("SELECT 'hello' AS greeting")
        value = result.rows[0][0]
        assert value is not None
        return value.decode("utf-8")
```

`simple_query` returns one `QueryResult` per statement, in execution order. Its `tag` is the complete command tag, such as `"SELECT 1"`, or `None` for an empty statement. Each result carries its `fields` and `rows`. Field descriptions preserve column names, table and column identifiers, type OIDs, sizes, modifiers and format codes. Each row is a tuple of owned bytes or `None` for SQL NULL. A zero-length value is `b""`. Results remain usable after closing the connection.

## Extended queries

`prepare` parses a statement and returns a `Description` with the server's parameter OIDs and result fields. An omitted name selects the unnamed statement or portal. Supply encoded parameter values when binding. A format code of 0 selects PostgreSQL text encoding and 1 selects binary encoding.

```python
async with await connect(dsn) as conn:
    statement = await conn.prepare("SELECT $1::int4 AS n", name="number")
    assert statement.parameter_types == [23]
    await conn.bind("number", [b"42"], portal="numbers", result_formats=[1])
    columns = await conn.describe("portal", "numbers")
    assert columns.fields[0].format_code == 1
    result = await conn.execute("numbers")
    value = result.rows[0][0]
    assert value is not None and int.from_bytes(value, "big", signed=True) == 42
    await conn.close_target("statement", "number")
```

`describe` and `close_target` accept either `"statement"` or `"portal"`. Bind leaves the extended-query cycle open. To fetch a batch, pass a positive `max_rows` to `execute` and execute the same portal again while `result.suspended` is true. A completed execution synchronizes the connection. PostgreSQL can then discard portals created outside an explicit transaction. Serialize the entire prepare/bind/execute sequence in application code when sharing one connection across tasks.

An empty prepared statement completes with `tag=None`, an empty list of rows, and `suspended=False`.

## Startup, TLS and errors

`conn.protocol_version` reports the negotiated wire version. `conn.server_parameters` returns a snapshot of the parameters reported during startup and subsequent exchanges. `conn.transaction_status` is the status in the last consumed `ReadyForQuery`.

For TCP, `sslmode=require` requests TLS through the PostgreSQL SSLRequest handshake and verifies the server certificate and hostname. Roots come from Python's default TLS trust store. Pass `cafile="path/to/ca.pem"` to trust a private CA. `sslmode=prefer` permits plaintext if the server declines TLS, and `sslmode=disable` selects plaintext. Unix domain sockets use the local socket transport. The pinned pgwire 0.42.3 direct-TLS ALPN check rejects the required `postgresql` protocol, so use the default `sslnegotiation=postgres`. Its client socket code also requires Unix. On Windows, `connect` raises `NotImplementedError`.

Server errors raise `pywire.client.DatabaseError`. Its `info` is a `pywire.errors.ErrorInfo` with the PostgreSQL SQLSTATE in `info.code` and any detail and hint from the server. After a recoverable database error, the client waits for ReadyForQuery before accepting another command. A fatal or panic response, a disconnect, or an incomplete recovery closes the connection. When the server supplied diagnostics, the exception retains them.

## Cancellation and protocol tooling

Call `await conn.cancel()` from a second task to interrupt a PostgreSQL query. It opens a separate connection using the original connection settings and backend key. The outstanding query reports the result, typically SQLSTATE `57014`. Canceling the *Python task* during an active socket operation closes the connection so unread replies cannot reach another caller. Canceling a task that is still waiting for the socket leaves the active exchange alone.

For direct protocol control, send an owned frontend message with `await conn.send(message)` and receive each typed backend message with `await conn.receive()`. Complete the entire wire exchange, including any required `Sync` and the corresponding `ReadyForQuery`, before resuming high-level operations. This interface supports protocols such as COPY where the caller supplies or consumes data frames.

Start `COPY FROM STDIN` with the raw interface so your code can send the data and finish the transfer when it receives `CopyInResponse`.

## Notifications

High-level query operations buffer `NotificationResponse` messages while
reading replies. Call `notifications, dropped = conn.drain_notifications()`
to take the buffered messages in arrival order and reset the dropped count.
The buffer keeps the latest 256 notifications. If more arrive, the count
reports how many older notifications were discarded since the previous drain.
The raw `receive()` method returns the next frame directly, including
notifications. Use it on a dedicated connection to wait for notifications
while idle.
