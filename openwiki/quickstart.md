---
type: quickstart
title: Quickstart & Repository Map
description: Overview of pywire (Python bindings for Rust pgwire), local build/test/lint commands, and wiki navigation map.
tags: [quickstart, overview, build, testing, pgwire]
verified:
  - by: openwiki/0.9.0
    at: 2026-11-30T00:12:02.695Z
sources:
  - id: openwiki-source-651d1fb6c9e49916a916ab51
    resource: repo://Cargo.toml
  - id: openwiki-source-012f2c78e3b1446dfc35803f
    resource: repo://Makefile
  - id: openwiki-source-05ccef8d4cf1698187f20464
    resource: repo://pyproject.toml
generated: { by: "codex", at: "2026-11-30T00:12:02.695Z" }
---

# Quickstart & Repository Map

`pywire` 0.42.0 provides Python 3.11+ bindings for the server side of the Rust `pgwire` crate. Maturin builds the `abi3-py311` extension against pgwire 0.42.3 and PyO3 0.30.

## Local Development Workflow

Install uv and a stable Rust toolchain. The Makefile installs Python tooling through the `dev` extra.

- `make build` builds and installs the native extension in editable mode with Maturin.
- `make test` runs pytest with branch coverage enabled and requires 100% coverage of `pywire`.
- `make lint` runs Ruff and Clippy, with Rust warnings treated as errors.
- `make typecheck` runs strict mypy, stubtest against the native module, and strict pyright.
- `make format` applies Ruff and Rust formatting.
- `make clean` removes the checkout's build artifacts and Python caches. Other worktrees, virtual environments, and shared Cargo build directories are preserved.

See the [contributor guide](../docs/contributing.md) for direct commands and the combined Rust and Python coverage gate. The [user guide](../docs/index.md) lives under `docs/` and is built with MkDocs.

## Wiki Task-Routing Map

- **FFI, Tokio/asyncio bridge, error hierarchy, and wire codecs**: [FFI & Runtime Architecture](architecture/ffi-and-runtime.md)
- **Server bootstrap, simple/extended queries, and sessions**: [Server & Query Lifecycle](workflows/server-and-queries.md)
- **Cleartext, SCRAM-SHA-256, stored verifiers, and TLS**: [Authentication & TLS](security/auth-and-tls.md)
