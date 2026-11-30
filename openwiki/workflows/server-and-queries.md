---
type: workflow
title: Server & Query Lifecycle
description: How pywire.server.serve manages TCP connections, per-connection SessionFactory state, simple and extended query protocols, and the sync wrapper.
tags: [workflow, server, queries, extended-query, sessions, copy]
verified:
  - by: openwiki/0.9.0
    at: 2026-11-30T00:05:35.165Z
sources:
  - id: openwiki-source-54d0d6bcbe30bf9318feebaf
    resource: repo://BINDING_STRATEGY.md
  - id: openwiki-source-9b90d7949ebdc6f3166e2a76
    resource: repo://pywire/copy.py
  - id: openwiki-source-4c6987090d81ebb80fc0ac71
    resource: repo://pywire/query.py
  - id: openwiki-source-53a4f2d3fe149472d40206f1
    resource: repo://pywire/server.py
  - id: openwiki-source-15caf556967bd05dbc54740c
    resource: repo://pywire/session.py
  - id: openwiki-source-d90238798061ad6c3545f562
    resource: repo://pywire/sync.py
  - id: openwiki-source-cfdf22ed32b894518c4374cf
    resource: repo://src/copy.rs
  - id: openwiki-source-f314ed3b08dd849d591fdb0f
    resource: repo://src/query.rs
generated: { by: "codex", at: "2026-11-30T00:05:35.165Z" }
---

# Server & Query Lifecycle

`pywire.server.serve(simple_query, addr, ...)` binds a TCP listener on Tokio and dispatches PostgreSQL wire-protocol connections to Python `asyncio` handlers (`pywire/server.py`).

## Server Bootstrap & Graceful Shutdown

- **Async entrypoint**: `serve(...)` wraps the Rust `_serve` future using an `asyncio.Event` shutdown signal and `asyncio.shield(...)`. Cancelling the `asyncio.Task` sets the shutdown flag, stops accepting new connections, and waits for in-flight portal/statement cleanup callbacks before returning.
- **Sync wrapper**. `pywire.sync.serve_forever` accepts the same options as `serve`, forwards them through `asyncio.run(...)`, and suppresses `KeyboardInterrupt` and `asyncio.CancelledError`.
- **Per-connection sessions**. A `SessionFactory[S]` creates one Python session per authenticated connection through `await session_factory.open(login)`. The session takes precedence over the process-wide query handlers. Structural types for simple queries, extended queries, and optional synchronous `close()` live in `pywire.session`.

## Simple Query Protocol

Subclass `pywire.query.SimpleQueryHandler` and implement `async def do_query(self, query: str) -> list[Response]` (`pywire/query.py`). Return `Response.query(...)`, `Response.execution(...)`, or `Response.error(info)` (or raise a `pywire.errors.Error` subclass).

## Extended Query Protocol

When clients use prepared statements (`Parse → Bind → Describe → Execute → Sync`), pass an `ExtendedQueryHandler` via `extended=` (or implement its methods on the per-connection session object). There is no automatic forwarding from extended queries to `SimpleQueryHandler` (`BINDING_STRATEGY.md`).

- `parse_statement(name, query, parameter_types) -> PreparedStatement`
- `describe_statement(statement) -> DescribeStatementResponse`
- `bind_portal(name, statement, parameters, parameter_formats, result_formats) -> Portal`
- `describe_portal(portal) -> DescribePortalResponse`
- `do_query(portal, max_rows) -> Response`
- Optional `close_statement(name)` and `close_portal(name)` cleanup hooks.

## COPY

For `COPY FROM STDIN`, return `Response.copy_in(handler, ...)` as the final response. Rust stores the receiver in the connection's session extensions and forwards incoming bytes to `handler.on_copy_data`. `on_copy_done` returns the row count for the `COPY` completion tag. A client abort calls `on_copy_fail` and receives SQLSTATE `57014`. The adapter clears the receiver on completion, abort, or a data callback error.

For `COPY TO STDOUT`, return `Response.copy_out(chunks, ...)` with an async iterable of bytes. See the [COPY user guide](../../docs/guides/copy.md) for examples and the behavior when that iterator raises mid-copy.
