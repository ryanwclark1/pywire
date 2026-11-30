---
type: security
title: Authentication & TLS
description: How pywire handles trust, cleartext, SCRAM-SHA-256, and stored SCRAM verifier authentication, along with TLS negotiation.
tags: [security, authentication, scram, tls, pgwire]
verified:
  - by: openwiki/0.9.0
    at: 2026-11-30T00:12:30.506Z
sources:
  - id: openwiki-source-65f3f83fc1c6871955f68a63
    resource: repo://pywire/auth.py
  - id: openwiki-source-53a4f2d3fe149472d40206f1
    resource: repo://pywire/server.py
  - id: openwiki-source-a148141c2bec852f3f46261e
    resource: repo://src/auth.rs
  - id: openwiki-source-fd0ea624e66774d0b945ce86
    resource: repo://src/scram_verifier.rs
  - id: openwiki-source-dfa02c19f5d8e4215d36f9c0
    resource: repo://src/server.rs
  - id: openwiki-source-2474212d3cebf96cd7d1f586
    resource: repo://tests/test_server.py
generated: { by: "codex", at: "2026-11-30T00:12:30.506Z" }
---

# Authentication & TLS

`pywire.server.serve` supports trust, cleartext, SCRAM-SHA-256, and SCRAM-SHA-256 with stored verifiers. With `auth=None`, the default configuration uses trust authentication.

## Password-Based Authentication (`AuthSource`)

For `"cleartext"` and `"scram-sha-256"`, callers subclass `pywire.auth.AuthSource` and implement `async def get_password(self, login: LoginInfo) -> Password`:

- `LoginInfo` is immutable. It carries the startup user and database, the remote host, optional TLS SNI, and the certificate chain as DER bytes when the client presents a certificate.
- `Password` holds raw password bytes and an optional `salt`.
- Raising `InvalidPassword` (or any `AuthError` subclass) rejects the client; other exceptions surface as server-side errors.
- `scram_iterations` (default `4096`) configures iteration count for `"scram-sha-256"` (`pywire/server.py`).

## Stored Verifier Authentication (`ScramVerifierSource`)

For `"scram-sha-256-verifier"`, callers subclass `pywire.auth.ScramVerifierSource` and implement `async def get_scram_verifier(self, login: LoginInfo) -> ScramVerifier | None`:

- `ScramVerifier.parse` parses PostgreSQL's `SCRAM-SHA-256$<iterations>:<salt>$<StoredKey>:<ServerKey>` format without ever keeping or needing the plaintext or salted password (`src/scram_verifier.rs`).
- Returning `None` for an unknown user runs the SCRAM exchange against a mock verifier derived from a per-server secret. An otherwise valid exchange fails at the proof step with the same error as a wrong password. The mock uses the server's `scram_iterations` setting and real verifiers use their stored counts. Keep those counts aligned for consistent challenge parameters.
- In verifier mode, after the SCRAM proof succeeds, the server opens the Python session before sending startup success. A session factory can reject the login at this point.

## TLS Configuration

`pywire.server.TLSConfig(cert, key, require=True)` configures the server certificate chain and private key in PEM format. When `require=True` (the default), plaintext connections are rejected. Set `client_ca` to a PEM CA bundle to require a trusted client certificate during the TLS handshake. Authentication callbacks and session factories can read the verified chain through `LoginInfo.client_certificates`.
