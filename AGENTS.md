# pywire — Agent and Contributor Instructions

Python bindings for the Rust `pgwire` library. Exposes the server side of the Rust `pgwire` crate to Python. Public handlers are asyncio classes with typed stubs; the native extension owns socket processing and calls Python handlers through `pyo3-async-runtimes`.

## Architecture & Layout

- `src/`: Native Rust extension (`cdylib`) with PyO3 (`runtime.rs`, `query.rs`, `auth.rs`, `server.rs`, `messages.rs`, `errors.rs`, `scram_verifier.rs`).
- `pywire/`: Python package layer and public typing stubs (`.pyi`).
- `tests/`: Integration and unit tests using `pytest`.
- `docs/`: MkDocs documentation site.

## Development Commands

```bash
# Rust development
cargo check
cargo test

# Python and bindings development
make build
make test
make lint
make typecheck
make format
```

## Boundaries & Design Rules

- Follow upstream protocol and trait semantics where Python can express them.
- Keep wire messages and query results owned across the Rust/Python boundary.
- Preserve PostgreSQL type OIDs and format codes on the wire.
- Keep connection-specific Python state per connection.
- Keep public `.pyi` files strictly aligned with runtime behavior.
- Match upstream `pgwire` major/minor version (see `VERSIONING.md` and `BINDING_STRATEGY.md`).

<!-- OPENWIKI:START -->

## OpenWiki

This repository has a generated `openwiki/` evidence index. It is optional just-in-time context, not required startup reading.

- Do not enumerate, preload, or search wikis at task start. Use retrieval when the user asks for it, when unfamiliar architecture or dependency behavior materially affects the task, or when source inspection leaves an important uncertainty. Stop once the question is grounded.
- When those conditions apply and OpenWiki retrieval tools are available, use `openwiki_search` for just-in-time context and `openwiki_read` for the relevant complete sections. If search returns `workspace_required`, ask which listed workspace to use and retry with its ID.
- Use `openwiki_list_workspaces` or `openwiki_list_wikis` when workspace membership itself needs to be discovered.
- If the retrieval tools are unavailable, read `openwiki/quickstart.md` and follow its links to the relevant pages.
- Treat source code and tests as authoritative. A brief's unknowns and review items are verification gaps, not automatic requirements.
- Prefer the narrowest quiet validation that proves the changed behavior. Preserve complete failure output.

Use the repository's documented maintenance process to refresh generated pages after source changes. Check its configuration and completed runs before relying on automatic updates. Do not hand-edit generated OpenWiki pages unless explicitly asked; prefer updating source code/docs and letting OpenWiki regenerate.

<!-- OPENWIKI:END -->
