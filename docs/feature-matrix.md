# pgwire and pywire feature matrix

This matrix describes the current **pywire 0.42** source, built against
**[pgwire 0.42.3](https://github.com/sunng87/pgwire/tree/v0.42.3)**.

pgwire is the Rust implementation. pywire builds it with `server-api-ring` and also enables
`client-api-ring` on Unix. The pgwire column includes APIs that require other
Cargo features. See [Versioning](versioning.md) for how the versions track
one another.

## Queries and data

| Capability | Rust pgwire | Python pywire |
| --- | --- | --- |
| Simple SQL queries | `SimpleQueryHandler` | [`SimpleQueryHandler.do_query`](guides/simple-queries.md) |
| Prepared and parameterized queries | `ExtendedQueryHandler`, statements, and portals | [`ExtendedQueryHandler`](guides/extended-query.md), with Python statement and portal objects |
| Stream query results | A stream of encoded rows | [`Response.stream`](guides/streaming.md) from an async iterable of rows |
| Text and binary field values | Field format codes and PostgreSQL type OIDs | [`Format` and `Type`](guides/types-and-formats.md), including custom nonzero OIDs |
| Encode values and rows | `ToSql`, `ToSqlText`, and `DataRowEncoder` | [`encode_value` and `encode_row`](guides/types-and-formats.md#encode-rows-and-parameters) encode common Python scalars. |
| COPY FROM STDIN and TO STDOUT | `CopyHandler` and COPY responses | [`Response.copy_in` and `Response.copy_out`](guides/copy.md) |
| Encode COPY data | `CopyEncoder` supports text, CSV, and binary | [`CopyRowEncoder`](guides/copy.md#formats) supports those formats with PostgreSQL's default settings. |
| Live COPY BOTH | `Response::CopyBoth` is present in 0.42.3. Its socket loop can wait for output before reading client data. | [Message codecs](guides/messages.md) are available. [Live duplex support](guides/copy.md#how-copy-both-works) awaits an upstream release that handles concurrent input and output. |
| Custom PostgreSQL errors | `PgWireError::UserError` and `ErrorInfo` | [`UserError(ErrorInfo(...))`](guides/errors.md) carries a SQLSTATE and error fields |
| SQL execution and storage | Supplied by the application | Supplied by the application |

## Connections and authentication

| Capability | Rust pgwire | Python pywire |
| --- | --- | --- |
| Accept connections | Tokio TCP and Unix socket processing | [`serve`](api/server.md) and [`serve_forever`](api/sync.md) accept TCP addresses and [`UnixSocket`](guides/lifecycle.md#unix-domain-sockets). |
| Per-connection state | Session extensions, statement stores, and portals | [`SessionFactory[S]`](guides/sessions.md) creates a Python session per connection |
| Prepared statement and portal storage | Replaceable Rust `PortalStore` on a custom client implementation | [Python lifecycle callbacks](guides/extended-query.md) manage application state. The backing protocol store is built in. |
| Authentication | Built-in trust, cleartext, MD5, SCRAM-SHA-256, and SASL OAuth handlers | [Trust, cleartext, explicit legacy MD5, SCRAM-SHA-256, stored SCRAM verifiers, and OAuth with a Python validator](guides/authentication.md). |
| Startup parameters | `ServerParameterProvider` | [`server_parameters`](guides/authentication.md#startup-parameters) overrides values advertised at login. |
| Startup authorization | Custom `StartupHandler` | [`on_startup`](guides/lifecycle.md#startup-cancellation-and-error-hooks) authorizes the authenticated login before session creation. |
| TLS and client certificates | TLS with a caller-supplied rustls acceptor | [`TLSConfig`](guides/tls.md) supports required TLS and mutual TLS with a PEM client CA bundle |
| Query cancellation | Cancel request handlers and connection management | [Cancels the running Python query coroutine](guides/lifecycle.md#cancel-requests). An optional `on_cancel` observes a matched cancellation. |
| Connection error hooks | Custom `ErrorHandler` | [`on_error`](guides/lifecycle.md#startup-cancellation-and-error-hooks) can rewrite the primary message while preserving SQLSTATE and severity. |

## Protocol APIs

| Capability | Rust pgwire | Python pywire |
| --- | --- | --- |
| Message encoding and decoding | Rust frontend and backend message types | [`pywire.messages`](guides/messages.md) exposes incremental frontend and backend decoding, including startup, TLS and GSS replies, and COPY BOTH frames |
| Unsolicited notices, notifications, and parameter updates | Rust handlers can send messages through the client sink | [`SessionConnection.send`](guides/sessions.md#send-a-notice-or-notification) queues messages for one connection at protocol boundaries. |
| Client connections | Optional Tokio client API | [`pywire.client`](guides/client.md) supports verified TLS, simple and extended queries, cancellation and typed wire messages on Linux and macOS. |
| Receive client notifications | `NotificationResponse` on the raw client stream | [`drain_notifications`](guides/client.md#notifications) retrieves notifications received during high-level queries. Raw `receive()` can wait on an idle connection. |

For examples of where the server API fits, see [When to use pywire](concepts.md#when-to-use-pywire).

## Update the matrix for a new version

When updating pgwire, take the exact version from `Cargo.lock` and link to
that upstream tag. Review new or changed public APIs against pywire's
bindings and integration tests. Record platform and configuration limits
alongside each capability. Update the Python series when bumping
`pyproject.toml`. See the [upstream release policy](versioning.md#response-to-upstream-releases).
