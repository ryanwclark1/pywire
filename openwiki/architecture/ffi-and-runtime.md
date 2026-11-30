---
type: architecture
title: FFI & Runtime Architecture
description: How pywire bridges Rust's pgwire crate and Tokio runtime to Python asyncio via PyO3 and pyo3-async-runtimes, including error translation and wire message codecs.
tags: [architecture, ffi, pyo3, tokio, asyncio, codecs, errors]
verified:
  - by: openwiki/0.9.0
    at: 2026-11-30T00:12:30.506Z
sources:
  - id: openwiki-source-164e2da859b5277df81c7d94
    resource: repo://.github/workflows/ci.yml
  - id: openwiki-source-54d0d6bcbe30bf9318feebaf
    resource: repo://BINDING_STRATEGY.md
  - id: openwiki-source-651d1fb6c9e49916a916ab51
    resource: repo://Cargo.toml
  - id: openwiki-source-51aed156c81d05f024cb49ed
    resource: repo://pywire/errors.py
  - id: openwiki-source-4a6156de4e24d2c368efa7b9
    resource: repo://pywire/messages.py
  - id: openwiki-source-036e4ab1114fae5dcf83228a
    resource: repo://src/errors.rs
  - id: openwiki-source-ed8bf05e307c6278442542c2
    resource: repo://src/lib.rs
  - id: openwiki-source-c48d30634a4e7eceedb56c5a
    resource: repo://src/messages.rs
  - id: openwiki-source-2ad914d05493f4304354349c
    resource: repo://src/runtime.rs
  - id: openwiki-source-84c3da84f739332a2ca321fd
    resource: repo://tests/test_errors.py
generated: { by: "codex", at: "2026-11-30T00:05:35.165Z" }
---

# FFI & Runtime Architecture

`pywire` exposes the server side of the Rust `pgwire` crate as an `abi3-py311` native extension (`pywire._pywire`) built with `maturin`. The native extension owns socket I/O, wire framing, and the Tokio multi-threaded runtime, while Python supplies asyncio handlers and typed stubs.

## Module Registration & Ownership

When Python imports `pywire._pywire`, the `#[pymodule]` entry point initializes the shared Tokio runtime through `runtime::init()`. It registers `supported_protocol_range`, the `errors`, `messages`, `auth`, `query`, `server`, and `types` submodules, and internal runtime test helpers.

Pure-Python modules define their types inline. Stubs for the extension live in `pywire/_pywire/`. CI runs mypy and pyright over the Python API and uses `mypy.stubtest` to compare native declarations with the built extension.

## Async Runtime Bridging

`pgwire` runs on Tokio while Python handlers run on `asyncio`. `src/runtime.rs` configures a single multi-threaded `tokio::runtime::Builder::new_multi_thread()` with `enable_all()` and hands it to `pyo3_async_runtimes::tokio::init`.

- **Rust → Python (`future_into_py`)**: Exposes Rust async operations (such as `serve`) as Python awaitables.
- **Python → Rust (`into_future`)**: Lifts Python coroutines returned by user handlers so Rust `pgwire` trait implementations can `.await` them.

## Error Hierarchy & Translation

`src/errors.rs` and `pywire/errors.py` map `pgwire::error::PgWireError` variants one-to-one to Python exception classes:

- **Root**: `pywire.errors.Error` (inherits from `Exception`), with mid-level umbrellas `ProtocolError` and `AuthError`.
- **I/O flattening**: `PgWireError::IoError` is flattened directly to Python's built-in `OSError` rather than a custom `pywire.errors` class.
- **Structured metadata**: `ErrorInfo` mirrors `pgwire::error::ErrorInfo` (severity, SQLSTATE code, message, and optional detail/hint/position fields).

Python handlers can raise `UserError(ErrorInfo(...))` to return the supplied SQLSTATE and error fields to the client.

## Wire Message Codecs

`pywire.messages` exposes codecs for simple and extended queries, COPY, startup and authentication, and asynchronous messages. The Rust registration in `src/messages.rs` adds the base classes and the additional codecs from `src/messages_ext.rs`. Codec classes provide `encode()` and `decode(data)` for complete wire frames. The shared decoder maps upstream protocol failures to Python exceptions and raises `ValueError` when pgwire reports that a frame is incomplete.
