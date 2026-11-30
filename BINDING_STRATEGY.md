# Binding strategy

pywire exposes server and client APIs from the Rust
[`pgwire`](https://crates.io/crates/pgwire) crate to Python. Public handlers
are asyncio classes with typed stubs. The native extension owns socket
processing and calls Python handlers through `pyo3-async-runtimes`.

## Design rules

- Follow upstream protocol and trait semantics where Python can express them.
  Keep wire messages and query results owned across the Rust/Python boundary.
- Preserve PostgreSQL type OIDs and format codes on the wire, including custom
  nonzero OIDs that `postgres-types` does not know by name.
- Hold connection-specific Python state per connection. Parsed statements and
  bound portals survive the matching extended-query phases; Close, Sync, and
  disconnect release the corresponding state.
- Type the pure-Python modules inline and describe the native extension only
  in the `pywire/_pywire/` stub package. CI checks both with mypy and pyright
  in strict mode and compares the stubs with the built module using
  `mypy.stubtest`; `stubtest-allowlist.txt` entries must explain themselves.
- Match the upstream pgwire major/minor version. Binding-only fixes increment
  pywire's patch version; consumers pin a tested Git commit.

## Current server surface

`pywire.server.serve` supports TCP and Unix sockets, simple and extended
queries, per-connection sessions, cancellation, streaming, and COPY FROM
STDIN and TO STDOUT. Authentication includes trust, cleartext, MD5,
SCRAM-SHA-256, and OAuth. TLS can require client certificates. The server
can push notices, notifications, and parameter updates with
`SessionConnection.send`. `pywire.sync.serve_forever` is the synchronous
wrapper.

An extended-query client requires an `ExtendedQueryHandler` or a session object
that implements its methods. There is no automatic forwarding from extended
query to the simple-query handler. Python `bind_portal` runs once for each Bind;
Describe and Execute receive that same Python portal object.

## Protocol utilities

`pywire.messages` exposes owned message codecs and incremental decoders.
`pywire.encoding` encodes common Python scalars for rows and bind
parameters. `pywire.copy.CopyRowEncoder` handles PostgreSQL's default
COPY formats. `pywire.client` exposes the native asyncio client, including
simple and extended queries and raw messages. Track upstream version and
platform limits in the [feature matrix](docs/feature-matrix.md).

Every binding change needs focused Rust tests for nontrivial conversion and
Python socket tests for behavior visible to PostgreSQL clients. The CI gate
checks formatting, lint, strict types, coverage, and cross-platform builds.
