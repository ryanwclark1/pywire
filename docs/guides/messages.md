# Wire messages

`pywire.messages` exposes pgwire's message codecs directly, for tools that
work below the handler API, such as protocol tests, proxies and traffic
dissectors. Construct a message from its fields, call `encode()` to get its
wire bytes, or use `Class.decode(data)` when you know the message type.
Messages are immutable, compare by value and are hashable.

```python
from pywire import messages

frame = messages.Parse("SELECT $1", name="s1", type_oids=[23]).encode()
assert frame[:1] == b"P"
assert messages.Parse.decode(frame).type_oids == [23]
```

## What's covered

| Area | Messages |
| --- | --- |
| Startup | `Startup`, `SslRequest`, `GssEncRequest`, `CancelRequest` (untagged), `SslResponse`, `GssEncResponse` (one byte), `NegotiateProtocolVersion`, `ParameterStatus`, `BackendKeyData` |
| Authentication | `Authentication` (tagged by `kind`), `PasswordMessageFamily`, `PasswordMessage`, `SASLInitialResponse`, `SASLResponse` |
| Simple query | `Query`, `RowDescription` + `FieldDescription`, `DataRow`, `CommandComplete`, `EmptyQueryResponse`, `ReadyForQuery` + `TransactionStatus` |
| Extended query | `Parse`, `Bind`, `Describe`, `Execute`, `Close`, `Sync`, `Flush`, `ParseComplete`, `BindComplete`, `CloseComplete`, `ParameterDescription`, `NoData`, `PortalSuspended` |
| COPY | `CopyData`, `CopyDone`, `CopyFail`, `CopyInResponse`, `CopyOutResponse`, `CopyBothResponse` |
| Asynchronous | `ErrorResponse`, `NoticeResponse`, `NotificationResponse` |
| Session end | `Terminate` |

Conventions:

- Statement and portal names are `str`, and `""` means unnamed.
- `Describe` and `Close` take `target="S"` (statement) or `"P"` (portal).
- `BackendKeyData` and `CancelRequest` keys are `bytes`: 4 bytes in protocol
  3.0, up to 256 in protocol 3.2.
- `ErrorResponse` and `NoticeResponse` fields are `(tag_byte, value)` pairs,
  using PostgreSQL's single-letter field codes (`ord("C")` for the SQLSTATE).

## Incremental decoding

Use `decode_frontend(data)` for bytes sent by a client and `decode_backend(data)`
for bytes sent by a server. Both return `(message, consumed)` for the first
complete message, or `None` when more bytes are needed. The returned message
owns its fields. Use the byte count to keep the rest of the input for the next
call.

```python
from pywire import messages

buffer = messages.Query("select 1").encode() + messages.Sync().encode()
while (result := messages.decode_frontend(buffer)) is not None:
    message, consumed = result
    buffer = buffer[consumed:]
    if isinstance(message, messages.Query):
        assert message.query == "select 1"
```

The caller tracks the connection phase. Pass `phase="startup"` to
`decode_frontend` for an untagged startup, cancel, SSL or GSS request.
On the backend, use `phase="ssl"` after an SSL request and `phase="gss"`
after a GSS request. The decoder consumes exactly one byte in either reply
phase. For example, `b"N"` decodes to `SslResponse(False)` or
`GssEncResponse(False)` according to the phase. Use the default
`phase="regular"` for tagged messages, including authentication and
`NegotiateProtocolVersion`.

During SSL or GSS negotiation a server may send a framed `ErrorResponse`
instead of the one-byte reply. If the first byte is `E`, close the
connection and report a negotiation failure. The error arrived before
server authentication, so keep its text out of user-facing errors.

Pass the negotiated `protocol_version=(3, 0)` or `(3, 2)` to either decoder.
The default is `(3, 2)`. Protocol 3.0 requires exactly four cancel-key
bytes and 3.2 accepts four through 256. `NegotiateProtocolVersion` preserves
the server's integer version field and ordered list of unsupported options.

A frontend `p` frame decodes to `PasswordMessageFamily`. Its `data` is the
original body, including any terminator. When the authentication exchange
identifies the payload, call `PasswordMessage.decode(frame)`,
`SASLInitialResponse.decode(frame)`, or `SASLResponse.decode(frame)` on
the original frame or on `message.encode()`.

## Errors

`decode` raises `ValueError` when the input is shorter than the length in
its header, and a `pywire.errors.ProtocolError` subclass for malformed
content detected by pgwire, such as a truncated fixed-width field. The
directional decoders raise a protocol error for invalid frames and
`ValueError` for unsupported phase or version settings.

## Driving a server by hand

The codecs make protocol-level tests short. This is how pywire's own tests
check behavior that drivers hide:

```python
reader, writer = await asyncio.open_connection("127.0.0.1", port)
writer.write(messages.Startup(parameters={"user": "alice"}).encode())
writer.write(messages.Query("SELECT 1").encode())
await writer.drain()
reply = await reader.read(65536)  # AuthenticationOk ... ReadyForQuery
```
