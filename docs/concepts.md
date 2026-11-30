# Wire protocol concepts

The PostgreSQL wire protocol defines the messages a PostgreSQL client and
server exchange over a connection. SQL is one kind of payload. The same
protocol carries startup parameters, authentication, typed rows, errors,
and bulk data.

An application that connects with `psql` or a Python driver expects this
message exchange from the server. pywire uses Rust pgwire to accept those
connections, decode messages, and encode responses. Your Python handlers
decide how to execute a request and what to return.

```mermaid
flowchart TD
    accTitle: Client, pywire server, and application handler
    accDescr: A client sends PostgreSQL protocol messages to pywire. Pywire calls the application handler and translates the returned result into protocol messages.
    client["PostgreSQL client"] <-->|"Protocol messages"| server["pywire server"]
    server <-->|"Handler calls and results"| app["Your Python code"]
```

## When to use pywire

Use pywire when an existing PostgreSQL client needs to connect to behavior
you implement in Python. For example, you can expose an analytics backend to
a SQL tool, route a supported set of queries to another service, or test a
client against a server that returns specific rows or SQLSTATEs.

Plan for the behavior your clients expect. A handler for a few report
queries might only need to return the right columns and rows. A general SQL
client might also inspect system catalogs, issue transaction commands, or
use prepared statements. Your application supplies those semantics and any
storage it needs. For a general-purpose SQL database with PostgreSQL's
planner, storage, and transaction engine, run PostgreSQL itself.

## Choosing a Python package

| Package | Role | Use it when |
| --- | --- | --- |
| pywire | PostgreSQL protocol server | Other programs need to connect to your Python service as a PostgreSQL endpoint. |
| [Psycopg 3](https://www.psycopg.org/psycopg3/docs/) | Synchronous and asynchronous PostgreSQL client | Your Python app needs a DB-API driver to query a PostgreSQL-compatible server. |
| [asyncpg](https://magicstack.github.io/asyncpg/current/) | PostgreSQL client for asyncio | Your Python app needs an async client with PostgreSQL-specific types and prepared statements. |
| [SQLAlchemy](https://docs.sqlalchemy.org/en/20/intro.html) | SQL toolkit and ORM | Your app needs query construction or object mapping on top of a database driver. |

A test can use a client package and pywire together. For example, run a
pywire server with a test handler, then connect to it with Psycopg.

## What happens on a connection

```mermaid
flowchart TD
    accTitle: PostgreSQL connection phases
    accDescr: The client connects, negotiates startup settings, then exchanges queries and results until the connection closes.
    connect["Open a TCP connection"] --> startup["Startup<br/>Version, optional TLS, authentication, parameters"]
    startup -->|ReadyForQuery| ready["Steady state<br/>Simple queries, extended queries, COPY"]
    ready --> close["Close the connection"]
```

1. **Startup.** Client and server negotiate the protocol version, optionally
   negotiate TLS, authenticate, and exchange the initial parameter set.
2. **Steady state.** The session enters a request/response loop until either
   side closes the connection.

The canonical reference for the protocol itself is
[PostgreSQL: Frontend/Backend Protocol](https://www.postgresql.org/docs/current/protocol.html).

## Message framing

Every steady-state message starts with a one-byte type tag, followed by a
big-endian 32-bit length (inclusive of the length itself), followed by the
body. Startup messages omit the type tag for historical reasons.

pgwire decodes these into Rust enums; pywire surfaces them as Python
classes in `pywire.messages` whose fields correspond to the protocol fields
one-to-one (see [Wire messages](guides/messages.md)). There is no
translation layer: the goal is to expose pgwire's semantics, not to invent
new ones.

## Layered API

pgwire — and therefore pywire — is layered:

| Layer       | What it is                                          | Best for                           |
| ----------- | --------------------------------------------------- | ---------------------------------- |
| `messages`  | Raw codecs (`pywire.messages`)                     | tooling: proxies, fuzzers, dissectors |
| `api`       | Handler traits (`pywire.auth`, `pywire.query`, `pywire.copy`) | servers: implement the handlers   |
| `tokio`     | Server bootstrap (`pywire.server.serve`)            | end-to-end use: bind a port and accept connections |

## What pywire does not give you

- **A database.** pywire is the protocol surface. The query execution, the
  storage, the catalog — those are yours to provide (or to delegate to
  another database).
- **A client.** Use `psycopg`, `asyncpg`, or any standard PostgreSQL
  client to talk *to* a pywire-powered server. pywire is the server side.
