"""Integration tests for `pywire.server`.

We don't pull in a full PostgreSQL client (psycopg / asyncpg) because
the wheel matrix doesn't carry them and our wire surface is still
narrow. Instead we:

1. Start the server on an ephemeral port.
2. Open a raw TCP connection, hand-construct Startup / Query / Password
   frames, and verify the server's response bytes parse cleanly back
   into the message types we expect.

This is enough to exercise the listen loop, the startup handshake,
the simple-query path, the response framing, and (now) the
cleartext-password auth flow — i.e. every piece of the server we ship
today.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ssl
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest

import pywire
from pywire import auth, errors, messages, query, server
from pywire._pywire import _test_bind_ephemeral
from pywire._pywire import serve as _native_serve


def test_server_is_exposed_under_pywire():
    assert pywire.server is server


def _password_message(password: bytes) -> bytes:
    """Hand-construct the wire bytes for a PostgreSQL PasswordMessage.

    Format: type byte 'p' + i32 length (incl. itself) + cstring(password).
    """
    body = password + b"\x00"
    length = 4 + len(body)
    return b"p" + length.to_bytes(4, "big") + body


async def _read_at_least(reader: asyncio.StreamReader, n: int) -> bytes:
    """Read until we have at least `n` bytes."""
    buf = b""
    while len(buf) < n:
        chunk = await reader.read(max(n - len(buf), 4096))
        if not chunk:
            break
        buf += chunk
    return buf


async def _await_with_data(reader: asyncio.StreamReader, timeout: float = 2.0) -> bytes:
    """Read whatever the server sends within `timeout` seconds."""
    deadline = asyncio.get_event_loop().time() + timeout
    buf = b""
    while asyncio.get_event_loop().time() < deadline:
        try:
            chunk = await asyncio.wait_for(reader.read(4096), timeout=0.2)
        except TimeoutError:
            if buf:
                return buf
            continue
        if not chunk:
            return buf
        buf += chunk
        # Heuristic: a `Z` (ReadyForQuery) is the server's "all done"
        # for one simple-query exchange. Stop reading once we see it.
        if b"Z" in chunk:
            await asyncio.sleep(0.05)
            try:
                buf += await asyncio.wait_for(reader.read(4096), timeout=0.05)
            except TimeoutError:
                pass
            return buf
    return buf


@contextlib.asynccontextmanager
async def _running_server(  # type: ignore[no-untyped-def]
    handler: query.SimpleQueryHandler,
    *,
    auth_source: auth.AuthSource | auth.ScramVerifierSource | auth.OAuthConfig | None = None,
    extended: query.ExtendedQueryHandler | None = None,
    auth_method: str = "cleartext",
    tls: server.TLSConfig | None = None,
    session_factory: server.SessionFactory[Any] | None = None,
    server_parameters: Mapping[str, str] | None = None,
    on_startup: server.StartupHook | None = None,
    on_cancel: server.CancelHook | None = None,
    on_error: server.ErrorHook | None = None,
):
    """Run `server.serve` on a free port, yield the port, cancel on exit."""
    port = await _test_bind_ephemeral()
    addr = f"127.0.0.1:{port}"
    task = asyncio.create_task(
        server.serve(
            handler,
            addr,
            auth=auth_source,
            extended=extended,
            auth_method=auth_method,  # type: ignore[arg-type]
            tls=tls,
            session_factory=session_factory,
            server_parameters=server_parameters,
            on_startup=on_startup,
            on_cancel=on_cancel,
            on_error=on_error,
        )
    )
    # Give the listener a moment to bind.
    await asyncio.sleep(0.05)
    try:
        yield port
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, BaseException):
            await task


async def test_startup_parameters_override_wire_defaults() -> None:
    def read_parameters(port: int) -> tuple[str | None, str | None]:
        with psycopg.connect(host="127.0.0.1", port=port, user="alice", sslmode="disable") as conn:
            return (
                conn.info.parameter_status("application_name"),
                conn.info.parameter_status("client_encoding"),
            )

    async with _running_server(
        _DummyHandler(), server_parameters={"application_name": "pywire-test"}
    ) as port:
        assert await asyncio.to_thread(read_parameters, port) == ("pywire-test", "UTF8")


async def test_startup_parameters_reject_nul() -> None:
    with pytest.raises(ValueError, match="server parameters.*NUL"):
        await server.serve(_DummyHandler(), "127.0.0.1:1", server_parameters={"name": "bad\0value"})


async def test_md5_authentication_with_psycopg() -> None:
    class Md5Source(auth.AuthSource):
        async def get_password(self, login: auth.LoginInfo) -> auth.Password:
            assert login.user == "alice"
            salt = b"salt"
            inner = hashlib.md5(b"correctalice", usedforsecurity=False).hexdigest().encode()
            digest = hashlib.md5(inner + salt, usedforsecurity=False).hexdigest()
            return auth.Password(f"md5{digest}".encode(), salt=salt)

    def connect(port: int, password: str) -> None:
        with psycopg.connect(
            host="127.0.0.1", port=port, user="alice", password=password, sslmode="disable"
        ) as conn:
            assert not conn.closed

    async with _running_server(_DummyHandler(), auth_source=Md5Source(), auth_method="md5") as port:
        await asyncio.to_thread(connect, port, "correct")
        with pytest.raises(psycopg.OperationalError, match="authentication"):
            await asyncio.to_thread(connect, port, "wrong")


async def test_md5_requires_an_auth_source() -> None:
    with pytest.raises(ValueError, match="MD5 authentication requires"):
        await server.serve(_DummyHandler(), "127.0.0.1:1", auth_method="md5")


async def test_md5_rejects_an_incorrect_salt_length() -> None:
    class BadSalt(auth.AuthSource):
        async def get_password(self, login: auth.LoginInfo) -> auth.Password:
            return auth.Password(b"md5example", salt=b"too long")

    async with _running_server(_DummyHandler(), auth_source=BadSalt(), auth_method="md5") as port:
        with pytest.raises(psycopg.OperationalError, match="FATAL:.*four-byte salt"):
            await asyncio.to_thread(
                lambda: psycopg.connect(
                    host="127.0.0.1", port=port, user="alice", sslmode="disable"
                )
            )


@pytest.mark.parametrize(
    ("identity", "skip_usermapping", "expected"),
    [
        ("alice", False, True),
        ("different-role", False, False),
        (None, False, False),
        ("different-role", True, True),
    ],
)
async def test_oauth_validates_bearer_token_during_startup(
    identity: str | None, skip_usermapping: bool, expected: bool
) -> None:
    class Validator(auth.OAuthValidator):
        async def validate(
            self, token: str, username: str, issuer: str, required_scopes: str
        ) -> auth.OAuthValidation:
            assert (token, username, issuer, required_scopes) == (
                "test-token",
                "alice",
                "https://issuer.invalid",
                "openid",
            )
            return auth.OAuthValidation(True, identity, {"realm": "test"})

    oauth = auth.OAuthConfig("https://issuer.invalid", "openid", Validator(), skip_usermapping)
    fixtures = Path(__file__).resolve().parent / "fixtures"
    cert = str(fixtures / "oauth-server.crt")
    tls = server.TLSConfig(cert, str(fixtures / "server.key"), require=False)
    context = ssl.create_default_context(cafile=cert)
    async with _running_server(
        _DummyHandler(), auth_source=oauth, auth_method="oauth", tls=tls
    ) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.SslRequest().encode())
            await writer.drain()
            assert await asyncio.wait_for(reader.readexactly(1), timeout=2.0) == b"S"
            await writer.start_tls(context, server_hostname="localhost")
            writer.write(messages.Startup(parameters={"user": "alice"}).encode())
            await writer.drain()
            header = await asyncio.wait_for(reader.readexactly(5), timeout=2.0)
            advertised = await asyncio.wait_for(
                reader.readexactly(int.from_bytes(header[1:], "big") - 4), timeout=2.0
            )
            assert b"OAUTHBEARER\0" in advertised
            writer.write(
                messages.SASLInitialResponse(
                    "OAUTHBEARER", b"n,,\x01auth=Bearer test-token\x01\x01"
                ).encode()
            )
            await writer.drain()
            result = await _await_with_data(reader)
            if expected:
                assert result.startswith(b"R\x00\x00\x00\x08\x00\x00\x00\x00")
            else:
                assert result.startswith(b"E")
                assert b"OAuth bearer authentication failed" in result
        finally:
            writer.close()
            await writer.wait_closed()


async def test_oauth_requires_tls_for_every_connection() -> None:
    class Validator(auth.OAuthValidator):
        async def validate(
            self, token: str, username: str, issuer: str, required_scopes: str
        ) -> auth.OAuthValidation:
            raise AssertionError("plaintext OAuth invoked the validator")

    oauth = auth.OAuthConfig("https://issuer.invalid", "openid", Validator())
    with pytest.raises(ValueError, match="OAuth authentication requires TLS"):
        await server.serve(_DummyHandler(), "127.0.0.1:1", auth=oauth, auth_method="oauth")

    fixtures = Path(__file__).resolve().parent / "fixtures"
    tls = server.TLSConfig(
        str(fixtures / "oauth-server.crt"), str(fixtures / "server.key"), require=False
    )
    async with _running_server(
        _DummyHandler(), auth_source=oauth, auth_method="oauth", tls=tls
    ) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "alice"}).encode())
            await writer.drain()
            reply = await _await_with_data(reader)
            assert reply.startswith(b"E")
            assert b"TLS is required" in reply
            assert b"OAUTHBEARER" not in reply
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.parametrize("failure", ["signature", "await", "result"])
async def test_oauth_callback_failures_redact_tokens(failure: str) -> None:
    class InvalidSignature:
        async def validate(self) -> None:
            pass

    class Raises:
        async def validate(self, token: str, user: str, issuer: str, scopes: str) -> None:
            raise ValueError(token)

    class InvalidResult:
        async def validate(self, token: str, user: str, issuer: str, scopes: str) -> None:
            return None

    invalid = {"signature": InvalidSignature(), "await": Raises(), "result": InvalidResult()}
    oauth = auth.OAuthConfig(
        "https://issuer.invalid", "openid", cast(auth.OAuthValidator, invalid[failure])
    )
    fixtures = Path(__file__).resolve().parent / "fixtures"
    cert = str(fixtures / "oauth-server.crt")
    tls = server.TLSConfig(cert, str(fixtures / "server.key"))
    context = ssl.create_default_context(cafile=cert)

    async with _running_server(
        _DummyHandler(), auth_source=oauth, auth_method="oauth", tls=tls
    ) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.SslRequest().encode())
            await writer.drain()
            assert await asyncio.wait_for(reader.readexactly(1), timeout=2) == b"S"
            await writer.start_tls(context, server_hostname="localhost")
            writer.write(messages.Startup(parameters={"user": "alice"}).encode())
            await writer.drain()
            header = await asyncio.wait_for(reader.readexactly(5), timeout=2)
            await asyncio.wait_for(
                reader.readexactly(int.from_bytes(header[1:], "big") - 4), timeout=2
            )
            writer.write(
                messages.SASLInitialResponse(
                    "OAUTHBEARER", b"n,,\x01auth=Bearer dummy-invalid-token\x01\x01"
                ).encode()
            )
            await writer.drain()
            error = await _await_with_data(reader)
            assert error.startswith(b"E")
            assert b"OAuth token validation failed" in error
            assert b"dummy-invalid-token" not in error
        finally:
            writer.close()
            await writer.wait_closed()


async def test_unexpected_query_during_authentication_is_rejected() -> None:
    class Source(auth.AuthSource):
        async def get_password(self, login: auth.LoginInfo) -> auth.Password:
            return auth.Password(b"test")

    async with _running_server(_DummyHandler(), auth_source=Source()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "alice"}).encode())
            await writer.drain()
            assert await asyncio.wait_for(reader.readexactly(9), timeout=2) == (
                b"R\x00\x00\x00\x08\x00\x00\x00\x03"
            )
            writer.write(messages.Query("SELECT 1").encode())
            await writer.drain()
            error = await _await_with_data(reader)
            assert error.startswith(b"E")
            assert b"08P01" in error
        finally:
            writer.close()
            await writer.wait_closed()


async def test_oauth_requires_config() -> None:
    class PasswordSource(auth.AuthSource):
        async def get_password(self, login: auth.LoginInfo) -> auth.Password:
            return auth.Password(b"")

    with pytest.raises(ValueError, match="requires auth=OAuthConfig"):
        await server.serve(_DummyHandler(), "127.0.0.1:1", auth_method="oauth")
    with pytest.raises(TypeError, match="requires auth=OAuthConfig"):
        await server.serve(
            _DummyHandler(), "127.0.0.1:1", auth_method="oauth", auth=PasswordSource()
        )


async def test_trust_startup_waits_for_session_authorization() -> None:
    class Refuse(server.SessionFactory[query.SimpleQueryHandler]):
        async def open(self, login: auth.LoginInfo) -> query.SimpleQueryHandler:
            raise errors.UserError(errors.ErrorInfo("ERROR", "28000", "session denied"))

    async with _running_server(_DummyHandler(), session_factory=Refuse()) as port:
        with pytest.raises(psycopg.OperationalError, match="FATAL:.*session denied"):
            await asyncio.to_thread(
                lambda: psycopg.connect(
                    host="127.0.0.1", port=port, user="alice", sslmode="disable"
                )
            )


async def test_simple_query_round_trip_over_tcp():
    """End-to-end: real socket, hand-crafted Startup + Query frames."""

    class Greeting(query.SimpleQueryHandler):
        async def do_query(self, q: str) -> list[query.Response]:
            return [
                query.Response.query(
                    fields=[query.FieldInfo("greeting", type_id=25)],
                    rows=[[b"hi"]],
                ),
            ]

    async with _running_server(Greeting()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            # Send Startup.
            startup = messages.Startup(parameters={"user": "tester"})
            writer.write(startup.encode())
            await writer.drain()
            # Read the auth-ok + parameters + BackendKeyData + ReadyForQuery.
            handshake = await _await_with_data(reader)
            # Server should reach ReadyForQuery state.
            assert b"Z" in handshake, f"no ReadyForQuery in handshake bytes: {handshake!r}"
            # Send a Query.
            writer.write(messages.Query("SELECT 'hi'").encode())
            await writer.drain()
            response = await _await_with_data(reader)
            # Response should include the column name and the row payload.
            assert b"greeting" in response
            assert b"hi" in response
            # And a final ReadyForQuery.
            assert b"Z" in response
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


async def test_native_server_future_remains_cancellable():
    closed = asyncio.Event()

    class Session(_DummyHandler):
        def close(self):
            closed.set()

    class Factory(server.SessionFactory[Any]):
        async def open(self, login):
            return Session()

    port = await _test_bind_ephemeral()
    running = _native_serve(_DummyHandler(), f"127.0.0.1:{port}", session_factory=Factory())
    await asyncio.sleep(0.05)
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(messages.Startup(parameters={"user": "tester"}).encode())
        await writer.drain()
        assert b"Z\x00\x00\x00\x05I" in await _await_with_data(reader)
        writer.write(messages.Query("SELECT 1").encode())
        await writer.drain()
        assert b"Z\x00\x00\x00\x05I" in await _await_with_data(reader)
    finally:
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        await asyncio.wait_for(closed.wait(), 2)
        writer.close()
        await writer.wait_closed()


async def test_session_factory_opens_and_closes_per_connection():
    events: list[tuple[str, str | None]] = []

    class Session(query.SimpleQueryHandler):
        async def do_query(self, q: str) -> list[query.Response]:
            return [query.Response.query([query.FieldInfo("session")], [[b"yes"]])]

        def close(self) -> None:
            events.append(("close", None))

    class Factory(server.SessionFactory[Any]):
        async def open(self, login: auth.LoginInfo) -> Session:
            events.append(("open", login.user))
            return Session()

    async with _running_server(_DummyHandler(), session_factory=Factory()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(messages.Startup(parameters={"user": "session-user"}).encode())
        await writer.drain()
        await _await_with_data(reader)
        writer.write(messages.Query("SELECT 1").encode())
        await writer.drain()
        assert b"yes" in await _await_with_data(reader)
        writer.close()
        await writer.wait_closed()
        await asyncio.sleep(0.05)

    assert events == [("open", "session-user"), ("close", None)]


async def test_server_cancellation_closes_active_sessions():
    events: list[str] = []

    class Session(query.SimpleQueryHandler):
        async def do_query(self, q: str) -> list[query.Response]:
            return []

        def close(self) -> None:
            events.append("close")

    class Factory(server.SessionFactory[Any]):
        async def open(self, login: auth.LoginInfo) -> Session:
            events.append("open")
            return Session()

    async with _running_server(_DummyHandler(), session_factory=Factory()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(messages.Startup(parameters={"user": "session-user"}).encode())
        await writer.drain()
        await _await_with_data(reader)
        assert events == ["open"]

    await asyncio.sleep(0.05)
    assert events == ["open", "close"]
    writer.close()
    await writer.wait_closed()


@pytest.mark.parametrize("failure", ["not-awaitable", "raised"])
async def test_session_factory_errors_reach_the_client(failure: str) -> None:
    class Factory(server.SessionFactory[Any]):
        async def open(self, login: auth.LoginInfo) -> object:
            raise errors.InvalidPassword("session rejected")

    factory = (
        cast(server.SessionFactory[Any], object()) if failure == "not-awaitable" else Factory()
    )

    async with _running_server(_DummyHandler(), session_factory=factory) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "rejected"}).encode())
            await writer.drain()
            payload = await _await_with_data(reader)
            assert b"E" in payload
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


async def test_handler_error_response_reaches_client():
    """A handler-raised `pywire.errors.QueryCanceled` becomes an
    ErrorResponse on the wire with the right `57014` SQLSTATE — not the
    generic `XX000` we'd see if every PyErr were flattened to
    `PgWireError::ApiError`."""

    class Failing(query.SimpleQueryHandler):
        async def do_query(self, q: str) -> list[query.Response]:
            raise errors.QueryCanceled("test cancel")

    async with _running_server(Failing()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "u"}).encode())
            await writer.drain()
            await _await_with_data(reader)  # handshake
            writer.write(messages.Query("SELECT 1").encode())
            await writer.drain()
            payload = await _await_with_data(reader)
            # PostgreSQL ErrorResponse type tag is 'E'.
            assert b"E" in payload[:1] or b"E" in payload
            assert b"cancel" in payload.lower()
            # ErrorResponse fields are tag-byte + cstring pairs;
            # SQLSTATE rides on field tag 'C'. Look for the
            # QueryCanceled SQLSTATE (57014) verbatim.
            assert b"57014" in payload, (
                f"expected QueryCanceled SQLSTATE 57014 in wire payload (got: {payload!r})"
            )
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


async def test_serve_rejects_invalid_address():
    with pytest.raises(ValueError):
        await server.serve(_DummyHandler(), "not-an-address")


async def test_serve_validates_security_options():
    with pytest.raises(ValueError, match="unsupported auth_method"):
        await server.serve(_DummyHandler(), "127.0.0.1:1", auth_method="invalid")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="requires auth"):
        await server.serve(_DummyHandler(), "127.0.0.1:1", auth_method="scram-sha-256")
    with pytest.raises(ValueError, match="at least 4096"):
        await server.serve(_DummyHandler(), "127.0.0.1:1", scram_iterations=1)
    with pytest.raises(OSError, match="TLS certificate"):
        await server.serve(
            _DummyHandler(),
            "127.0.0.1:1",
            tls=server.TLSConfig("missing.crt", "missing.key"),
        )
    with pytest.raises(ValueError, match="requires tls_cert"):
        _native_serve(_DummyHandler(), "127.0.0.1:1", require_tls=True)
    with pytest.raises(ValueError, match="supplied together"):
        _native_serve(_DummyHandler(), "127.0.0.1:1", tls_cert="missing.crt")


async def test_serve_validates_tls_files(tmp_path: Path) -> None:
    fixtures = Path(__file__).parent / "fixtures"
    with pytest.raises(OSError, match="TLS key"):
        await server.serve(
            _DummyHandler(),
            "127.0.0.1:1",
            tls=server.TLSConfig(str(fixtures / "server.crt"), "missing.key"),
        )
    bad_certificate = tmp_path / "bad.crt"
    bad_key = tmp_path / "bad.key"
    bad_certificate.write_text("not a certificate")
    bad_key.write_text("not a key")
    with pytest.raises(ValueError):
        await server.serve(
            _DummyHandler(),
            "127.0.0.1:1",
            tls=server.TLSConfig(str(bad_certificate), str(bad_key)),
        )


_CORRUPT_PEM = "-----BEGIN CERTIFICATE-----\n{body}\n-----END CERTIFICATE-----\n"


@pytest.mark.parametrize(
    ("cert", "key", "client_ca", "match"),
    [
        # A CERTIFICATE block whose base64 does not decode.
        (_CORRUPT_PEM.format(body="!!!!"), "server.key", None, None),
        # A well-formed certificate paired with someone else's key.
        ("server.crt", "client.key", None, None),
        # A client-CA file with no certificates in it.
        ("server.crt", "server.key", "", "TLS client CA"),
        # A client-CA block that decodes but is not a certificate.
        ("server.crt", "server.key", _CORRUPT_PEM.format(body="AAAA"), None),
    ],
    ids=["corrupt-cert", "mismatched-key", "empty-ca", "corrupt-ca"],
)
async def test_serve_rejects_unusable_tls_material(
    tmp_path: Path, cert: str, key: str, client_ca: str | None, match: str | None
) -> None:
    fixtures = Path(__file__).parent / "fixtures"

    def path(value: str) -> str:
        if (fixtures / value).is_file():
            return str(fixtures / value)
        written = tmp_path / f"material-{len(list(tmp_path.iterdir()))}.pem"
        written.write_text(value)
        return str(written)

    tls = server.TLSConfig(
        path(cert), path(key), client_ca=None if client_ca is None else path(client_ca)
    )
    with pytest.raises(ValueError, match=match):
        await server.serve(_DummyHandler(), "127.0.0.1:1", tls=tls)


async def test_describe_results_with_wrong_types_become_errors() -> None:
    """A session whose describe_* returns ill-typed values gets an
    ErrorResponse, not a crash, and the connection stays usable."""

    class WrongParameters:
        parameter_types = ["not an oid"]
        fields: list[object] = []

    class WrongFields:
        parameter_types: list[int] = []
        fields = [object()]

    statement_results: list[object] = [WrongParameters(), WrongFields()]

    class Extended(query.ExtendedQueryHandler):
        async def parse_statement(self, name, q, parameter_types):
            return query.PreparedStatement(name, q, parameter_types)

        async def describe_statement(self, statement):
            return statement_results.pop(0)

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            return query.Portal(name, statement)

        async def describe_portal(self, portal):
            return WrongFields()

        async def do_query(self, portal, max_rows):
            return query.Response.empty()

    async with _running_server(_DummyHandler(), extended=Extended()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "tester"}).encode())
            await writer.drain()
            await _await_with_data(reader)
            for describe in (b"Ss1\x00", b"Ss1\x00", b"Pp1\x00"):
                writer.write(
                    _frontend_message(b"P", b"s1\x00SELECT 1\x00\x00\x00")
                    + _frontend_message(b"B", b"p1\x00s1\x00" + b"\x00" * 6)
                    + _frontend_message(b"D", describe)
                    + _frontend_message(b"S")
                )
                await writer.drain()
                reply = await _await_with_data(reader)
                assert b"E" in reply and reply.endswith(b"Z\x00\x00\x00\x05I")
                writer.write(_frontend_message(b"C", b"Ss1\x00") + _frontend_message(b"S"))
                await writer.drain()
                await _await_with_data(reader)
        finally:
            writer.close()
            await writer.wait_closed()


async def test_serve_surfaces_bind_failure_as_os_error():
    """A second `serve` on the same port should fail at bind time."""
    port = await _test_bind_ephemeral()
    addr = f"127.0.0.1:{port}"
    first = asyncio.create_task(server.serve(_DummyHandler(), addr))
    await asyncio.sleep(0.05)  # let the first server bind
    try:
        with pytest.raises(OSError):
            await server.serve(_DummyHandler(), addr)
    finally:
        first.cancel()
        with contextlib.suppress(asyncio.CancelledError, BaseException):
            await first


class _DummyHandler(query.SimpleQueryHandler):
    async def do_query(self, q: str) -> list[query.Response]:
        return []


def _frontend_message(kind: bytes, body: bytes = b"") -> bytes:
    return kind + (len(body) + 4).to_bytes(4, "big") + body


def _transaction_response(command: str) -> query.Response:
    if command == "BEGIN":
        return query.Response.execution(command, transaction="start")
    if command in {"COMMIT", "ROLLBACK"}:
        return query.Response.execution(command, transaction="end")
    return query.Response.execution(command)


async def test_extended_query_binary_stream_and_portal_suspension():
    calls: list[tuple[str, object]] = []
    bound_portals: dict[str, query.Portal] = {}

    class Extended(query.ExtendedQueryHandler):
        async def parse_statement(
            self, name: str, q: str, parameter_types: list[int]
        ) -> query.PreparedStatement:
            calls.append(("parse", name))
            return query.PreparedStatement(name, q, parameter_types)

        async def describe_statement(
            self, statement: query.PreparedStatement
        ) -> query.DescribeStatementResponse:
            return query.DescribeStatementResponse([23], [query.FieldInfo("v", type_id=23)])

        async def bind_portal(
            self,
            name: str,
            statement: query.PreparedStatement,
            parameters: list[bytes | None],
            parameter_formats: list[int],
            result_formats: list[int],
        ) -> query.Portal:
            calls.append(("bind", (parameter_formats, result_formats)))
            portal = query.Portal(
                name,
                statement,
                parameters,
                parameter_formats,
                result_formats,
            )
            bound_portals[name] = portal
            return portal

        async def describe_portal(self, portal: query.Portal) -> query.DescribePortalResponse:
            calls.append(("describe_portal", id(portal)))
            return query.DescribePortalResponse([query.FieldInfo("v", type_id=23, format=1)])

        async def do_query(self, portal: query.Portal, max_rows: int) -> query.Response:
            calls.append(("execute", id(portal)))

            async def rows() -> AsyncIterator[list[bytes | None]]:
                start = int.from_bytes(portal.parameters[0] or b"", "big", signed=True)
                for value in range(start, start + 3):
                    yield [value.to_bytes(4, "big", signed=True)]

            return query.Response.stream(
                [query.FieldInfo("v", type_id=23, format=1)],
                rows(),
            )

        async def close_portal(self, name: str) -> None:
            calls.append(("close_portal", name))
            bound_portals.pop(name, None)

        async def close_statement(self, name: str) -> None:
            calls.append(("close_statement", name))

    async with _running_server(_DummyHandler(), extended=Extended()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "tester"}).encode())
            await writer.drain()
            await _await_with_data(reader)

            parse = b"s1\x00SELECT $1::int\x00" + (1).to_bytes(2, "big") + (23).to_bytes(4, "big")
            bind = (
                b"p1\x00s1\x00"
                + (1).to_bytes(2, "big")
                + (1).to_bytes(2, "big")
                + (1).to_bytes(2, "big")
                + (4).to_bytes(4, "big")
                + (7).to_bytes(4, "big", signed=True)
                + (1).to_bytes(2, "big")
                + (1).to_bytes(2, "big")
            )
            describe_statement = b"Ss1\x00"
            describe = b"Pp1\x00"
            execute = b"p1\x00" + (2).to_bytes(4, "big")
            writer.write(
                _frontend_message(b"P", parse)
                + _frontend_message(b"D", describe_statement)
                + _frontend_message(b"B", bind)
                + _frontend_message(b"D", describe)
                + _frontend_message(b"E", execute)
                + _frontend_message(b"E", execute)
                + _frontend_message(b"H")
            )
            await writer.drain()
            payload = await _await_with_data(reader)
            assert b"s" in payload  # PortalSuspended
            assert b"v\x00" in payload
            assert all(value.to_bytes(4, "big") in payload for value in (7, 8, 9))
            assert ("parse", "s1") in calls
            assert ("bind", ([1], [1])) in calls
            assert sum(kind == "bind" for kind, _ in calls) == 1
            assert [value for kind, value in calls if kind == "describe_portal"] == [
                value for kind, value in calls if kind == "execute"
            ]
            first_portal = bound_portals["p1"]
            writer.write(_frontend_message(b"B", bind) + _frontend_message(b"H"))
            await writer.drain()
            duplicate = await _await_with_data(reader)
            assert b"42P03" in duplicate
            assert b"2\x00\x00\x00\x04" not in duplicate  # no BindComplete
            assert bound_portals["p1"] is first_portal
            writer.write(_frontend_message(b"S"))
            await writer.drain()
            await _await_with_data(reader)
            assert calls[-1] == ("close_portal", "p1")
            writer.write(_frontend_message(b"C", b"Ss1\x00") + _frontend_message(b"S"))
            await writer.drain()
            assert b"3" in await _await_with_data(reader)
            assert calls[-2:] == [("close_portal", "p1"), ("close_statement", "s1")]
            assert "p1" not in bound_portals
            writer.write(_frontend_message(b"C", b"Xmissing\x00") + _frontend_message(b"S"))
            await writer.drain()
            invalid_close = await _await_with_data(reader)
            assert b"08P01" in invalid_close
            assert b"3\x00\x00\x00\x04" not in invalid_close  # no CloseComplete
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


@pytest.mark.parametrize("sql", ["; ;", "-- comment", "/* outer /* inner */ end */"])
async def test_empty_extended_statement_skips_python_parser(sql: str) -> None:
    class Extended(query.ExtendedQueryHandler):
        async def parse_statement(self, name, q, parameter_types):
            raise AssertionError("empty statements must not reach the parser")

        async def describe_statement(self, statement):
            raise AssertionError("empty statements must not reach describe")

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            raise AssertionError("empty statements must not reach bind")

        async def describe_portal(self, portal):
            raise AssertionError("empty portals must not reach describe")

        async def do_query(self, portal, max_rows):
            raise AssertionError("empty portals must not reach execute")

    async with _running_server(_DummyHandler(), extended=Extended()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "tester"}).encode())
            await writer.drain()
            await _await_with_data(reader)
            writer.write(
                _frontend_message(b"P", b"empty\x00" + sql.encode() + b"\x00\x00\x00")
                + _frontend_message(b"D", b"Sempty\x00")
                + _frontend_message(b"B", b"portal\x00empty\x00\x00\x00\x00\x00\x00\x00")
                + _frontend_message(b"D", b"Pportal\x00")
                + _frontend_message(b"E", b"portal\x00\x00\x00\x00\x00")
                + _frontend_message(b"S")
            )
            await writer.drain()
            payload = await _await_with_data(reader)
            assert b"I\x00\x00\x00\x04" in payload  # EmptyQueryResponse
            assert b"n\x00\x00\x00\x04" in payload  # NoData
            assert b"Z" in payload
            malformed_bind = (
                b"bad\x00empty\x00"
                + (2).to_bytes(2, "big")
                + (0).to_bytes(2, "big") * 2
                + (0).to_bytes(2, "big")
                + (0).to_bytes(2, "big")
            )
            writer.write(_frontend_message(b"B", malformed_bind) + _frontend_message(b"S"))
            await writer.drain()
            malformed_response = await _await_with_data(reader)
            assert b"08P01" in malformed_response
            assert b"2\x00\x00\x00\x04" not in malformed_response  # no BindComplete
            malformed_results = (
                b"bad\x00empty\x00"
                + (0).to_bytes(2, "big")
                + (0).to_bytes(2, "big")
                + (2).to_bytes(2, "big")
                + (0).to_bytes(2, "big") * 2
            )
            writer.write(_frontend_message(b"B", malformed_results) + _frontend_message(b"S"))
            await writer.drain()
            assert b"08P01" in await _await_with_data(reader)
            invalid_code = (
                b"bad\x00empty\x00"
                + (0).to_bytes(2, "big")
                + (0).to_bytes(2, "big")
                + (1).to_bytes(2, "big")
                + (2).to_bytes(2, "big")
            )
            writer.write(_frontend_message(b"B", invalid_code) + _frontend_message(b"S"))
            await writer.drain()
            assert b"08P01" in await _await_with_data(reader)
            writer.write(_frontend_message(b"C", b"Sempty\x00") + _frontend_message(b"S"))
            await writer.drain()
            assert b"3\x00\x00\x00\x04" in await _await_with_data(reader)
            writer.write(
                _frontend_message(b"E", b"portal\x00\x00\x00\x00\x00") + _frontend_message(b"S")
            )
            await writer.drain()
            assert b"E" in await _await_with_data(reader)
        finally:
            writer.close()
            await writer.wait_closed()


async def test_unnamed_statement_replacement_closes_dependent_portals():
    closed: list[tuple[str, str]] = []
    parsed_names: list[str] = []

    class Extended(query.ExtendedQueryHandler):
        async def parse_statement(self, name, q, parameter_types):
            parsed_names.append(name)
            return query.PreparedStatement(name, q, parameter_types)

        async def describe_statement(self, statement):
            return query.DescribeStatementResponse([], [])

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            return query.Portal(name, statement)

        async def describe_portal(self, portal):
            return query.DescribePortalResponse([])

        async def do_query(self, portal, max_rows):
            return query.Response.empty()

        async def close_portal(self, name):
            closed.append(("portal", name))

        async def close_statement(self, name):
            closed.append(("statement", name))

    async with _running_server(_DummyHandler(), extended=Extended()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "tester"}).encode())
            await writer.drain()
            await _await_with_data(reader)
            writer.write(
                _frontend_message(b"P", b"\x00SELECT 1\x00\x00\x00")
                + _frontend_message(b"B", b"p1\x00\x00\x00\x00\x00\x00\x00\x00")
                + _frontend_message(b"H")
            )
            await writer.drain()
            await _await_with_data(reader)
            writer.write(
                _frontend_message(b"P", b"\x00SELECT 3\x00\x00\x00")
                + _frontend_message(b"B", b"p2\x00\x00\x00\x00\x00\x00\x00\x00")
                + _frontend_message(b"H")
            )
            await writer.drain()
            await _await_with_data(reader)
            assert closed == [("portal", "p1"), ("statement", parsed_names[0])]
            writer.write(_frontend_message(b"Q", b"SELECT 2\x00"))
            await writer.drain()
            await _await_with_data(reader)
            assert closed == [
                ("portal", "p1"),
                ("statement", parsed_names[0]),
                ("portal", "p2"),
                ("statement", parsed_names[1]),
            ]
            writer.write(
                _frontend_message(b"E", b"p2\x00\x00\x00\x00\x00") + _frontend_message(b"S")
            )
            await writer.drain()
            assert b"E" in await _await_with_data(reader)
            writer.write(
                _frontend_message(b"P", b"s3\x00SELECT 4\x00\x00\x00")
                + _frontend_message(b"B", b"p3\x00s3\x00" + b"\x00" * 6)
                + _frontend_message(b"S")
            )
            await writer.drain()
            await _await_with_data(reader)
            assert closed[-1] == ("portal", "p3")
            writer.write(
                _frontend_message(b"E", b"p3\x00\x00\x00\x00\x00") + _frontend_message(b"S")
            )
            await writer.drain()
            assert b"E" in await _await_with_data(reader)
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.parametrize("disconnect", ["socket", "server"])
async def test_extended_resources_close_on_disconnect(disconnect: str) -> None:
    closed: list[tuple[str, str]] = []
    done = asyncio.Event()

    class Extended(query.ExtendedQueryHandler):
        async def parse_statement(self, name, q, parameter_types):
            return query.PreparedStatement(name, q, parameter_types)

        async def describe_statement(self, statement):
            return query.DescribeStatementResponse([], [])

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            return query.Portal(name, statement)

        async def describe_portal(self, portal):
            return query.DescribePortalResponse([])

        async def do_query(self, portal, max_rows):
            return query.Response.empty()

        async def close_portal(self, name):
            closed.append(("portal", name))

        async def close_statement(self, name):
            closed.append(("statement", name))
            done.set()

    async with _running_server(_DummyHandler(), extended=Extended()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(messages.Startup(parameters={"user": "tester"}).encode())
        await writer.drain()
        await _await_with_data(reader)
        writer.write(
            _frontend_message(b"P", b"s1\x00SELECT 1\x00\x00\x00")
            + _frontend_message(b"B", b"p1\x00s1\x00" + b"\x00" * 6)
            + _frontend_message(b"H")
        )
        await writer.drain()
        await _await_with_data(reader)
        assert closed == []
        if disconnect == "socket":
            writer.close()
            await writer.wait_closed()
            await asyncio.wait_for(done.wait(), 2)
    if disconnect == "server":
        await asyncio.wait_for(done.wait(), 2)
        writer.close()
        await writer.wait_closed()
    assert closed == [("portal", "p1"), ("statement", "s1")]


async def test_named_parse_rejects_duplicate_statement():
    parsed: list[str] = []

    class Extended(query.ExtendedQueryHandler):
        async def parse_statement(self, name, q, parameter_types):
            parsed.append(name)
            return query.PreparedStatement(name, q, parameter_types)

        async def describe_statement(self, statement):
            return query.DescribeStatementResponse([], [])

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            return query.Portal(name, statement)

        async def describe_portal(self, portal):
            return query.DescribePortalResponse([])

        async def do_query(self, portal, max_rows):
            return query.Response.empty()

    async with _running_server(_DummyHandler(), extended=Extended()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "tester"}).encode())
            await writer.drain()
            await _await_with_data(reader)
            parse = _frontend_message(b"P", b"s1\x00SELECT 1\x00\x00\x00")
            writer.write(parse + _frontend_message(b"S"))
            await writer.drain()
            assert b"1\x00\x00\x00\x04" in await _await_with_data(reader)
            writer.write(parse + _frontend_message(b"S"))
            await writer.drain()
            response = await _await_with_data(reader)
            assert b"42P05" in response
            assert b"1\x00\x00\x00\x04" not in response
            assert parsed == ["s1"]
        finally:
            writer.close()
            await writer.wait_closed()


async def test_transaction_status_preserves_portal_until_commit():
    closed: list[str] = []

    class Extended(query.ExtendedQueryHandler):
        async def parse_statement(self, name, q, parameter_types):
            return query.PreparedStatement(name, q, parameter_types)

        async def describe_statement(self, statement):
            return query.DescribeStatementResponse([], [])

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            return query.Portal(name, statement)

        async def describe_portal(self, portal):
            return query.DescribePortalResponse([])

        async def do_query(self, portal, max_rows):
            return _transaction_response(portal.statement.query)

        async def close_portal(self, name):
            closed.append(name)

    async with _running_server(_DummyHandler(), extended=Extended()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "tester"}).encode())
            await writer.drain()
            await _await_with_data(reader)

            def execute(sql: bytes, statement: bytes, portal: bytes, *, sync: bool = True) -> bytes:
                return (
                    _frontend_message(b"P", statement + b"\x00" + sql + b"\x00\x00\x00")
                    + _frontend_message(b"B", portal + b"\x00" + statement + b"\x00" + b"\x00" * 6)
                    + _frontend_message(b"E", portal + b"\x00\x00\x00\x00\x00")
                    + (_frontend_message(b"S") if sync else b"")
                )

            writer.write(execute(b"BEGIN", b"begin", b"p_begin"))
            await writer.drain()
            assert b"Z\x00\x00\x00\x05T" in await _await_with_data(reader)
            assert closed == []
            writer.write(execute(b"SELECT", b"select", b"p_select"))
            await writer.drain()
            assert b"Z\x00\x00\x00\x05T" in await _await_with_data(reader)
            assert closed == []
            writer.write(
                execute(b"COMMIT", b"commit", b"p_commit", sync=False)
                + _frontend_message(b"E", b"p_select\x00\x00\x00\x00\x00")
                + _frontend_message(b"S")
            )
            await writer.drain()
            response = await _await_with_data(reader)
            assert b"Z\x00\x00\x00\x05I" in response
            assert b"p_select" in response  # the pipelined Execute cannot reuse an expired portal
            assert sorted(closed) == ["p_begin", "p_commit", "p_select"]
            writer.write(
                _frontend_message(b"C", b"Sbegin\x00")
                + _frontend_message(b"C", b"Sselect\x00")
                + _frontend_message(b"C", b"Scommit\x00")
                + _frontend_message(b"S")
            )
            await writer.drain()
            await _await_with_data(reader)
        finally:
            writer.close()
            await writer.wait_closed()


async def test_simple_query_closes_unnamed_portal_bound_to_named_statement():
    closed: list[str] = []

    class Simple(query.SimpleQueryHandler):
        async def do_query(self, q):
            return [_transaction_response(q)]

    class Extended(query.ExtendedQueryHandler):
        async def parse_statement(self, name, q, parameter_types):
            return query.PreparedStatement(name, q, parameter_types)

        async def describe_statement(self, statement):
            return query.DescribeStatementResponse([], [])

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            return query.Portal(name, statement)

        async def describe_portal(self, portal):
            return query.DescribePortalResponse([])

        async def do_query(self, portal, max_rows):
            return query.Response.empty()

        async def close_portal(self, name):
            closed.append(name)

    async with _running_server(Simple(), extended=Extended()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "tester"}).encode())
            await writer.drain()
            await _await_with_data(reader)
            writer.write(messages.Query("BEGIN").encode())
            await writer.drain()
            assert b"Z\x00\x00\x00\x05T" in await _await_with_data(reader)
            writer.write(
                _frontend_message(b"P", b"s1\x00SELECT 1\x00\x00\x00")
                + _frontend_message(b"B", b"\x00s1\x00" + b"\x00" * 6)
                + _frontend_message(b"S")
            )
            await writer.drain()
            assert b"Z\x00\x00\x00\x05T" in await _await_with_data(reader)
            assert closed == []
            writer.write(
                _frontend_message(b"B", b"\x00s1\x00" + b"\x00" * 6) + _frontend_message(b"S")
            )
            await writer.drain()
            assert b"Z\x00\x00\x00\x05T" in await _await_with_data(reader)
            assert closed == ["POSTGRESQL_DEFAULT_NAME"]
            writer.write(messages.Query("SELECT 2").encode())
            await writer.drain()
            assert b"Z\x00\x00\x00\x05T" in await _await_with_data(reader)
            assert closed == ["POSTGRESQL_DEFAULT_NAME", "POSTGRESQL_DEFAULT_NAME"]
        finally:
            writer.close()
            await writer.wait_closed()


async def test_idle_commit_expires_portals_before_pipelined_execute():
    closed: list[str] = []

    class Extended(query.ExtendedQueryHandler):
        async def parse_statement(self, name, q, parameter_types):
            return query.PreparedStatement(name, q, parameter_types)

        async def describe_statement(self, statement):
            return query.DescribeStatementResponse([], [])

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            return query.Portal(name, statement)

        async def describe_portal(self, portal):
            return query.DescribePortalResponse([])

        async def do_query(self, portal, max_rows):
            return _transaction_response(portal.statement.query)

        async def close_portal(self, name):
            closed.append(name)

    async with _running_server(_DummyHandler(), extended=Extended()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "tester"}).encode())
            await writer.drain()
            await _await_with_data(reader)
            writer.write(
                _frontend_message(b"P", b"s1\x00SELECT 1\x00\x00\x00")
                + _frontend_message(b"B", b"p1\x00s1\x00" + b"\x00" * 6)
                + _frontend_message(b"P", b"commit\x00COMMIT\x00\x00\x00")
                + _frontend_message(b"B", b"p_commit\x00commit\x00" + b"\x00" * 6)
                + _frontend_message(b"E", b"p_commit\x00\x00\x00\x00\x00")
                + _frontend_message(b"E", b"p1\x00\x00\x00\x00\x00")
                + _frontend_message(b"S")
            )
            await writer.drain()
            response = await _await_with_data(reader)
            assert b"Z\x00\x00\x00\x05I" in response
            assert b"p1" in response  # the pipelined Execute cannot reuse the expired portal
            assert sorted(closed) == ["p1", "p_commit"]
            writer.write(
                _frontend_message(b"C", b"Ss1\x00")
                + _frontend_message(b"C", b"Scommit\x00")
                + _frontend_message(b"S")
            )
            await writer.drain()
            await _await_with_data(reader)
        finally:
            writer.close()
            await writer.wait_closed()


async def test_simple_query_commit_closes_named_portals():
    closed: list[str] = []

    class Simple(query.SimpleQueryHandler):
        async def do_query(self, q):
            return [_transaction_response(q)]

    class Extended(query.ExtendedQueryHandler):
        async def parse_statement(self, name, q, parameter_types):
            return query.PreparedStatement(name, q, parameter_types)

        async def describe_statement(self, statement):
            return query.DescribeStatementResponse([], [])

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            return query.Portal(name, statement)

        async def describe_portal(self, portal):
            return query.DescribePortalResponse([])

        async def do_query(self, portal, max_rows):
            return query.Response.empty()

        async def close_portal(self, name):
            closed.append(name)

    async with _running_server(Simple(), extended=Extended()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "tester"}).encode())
            await writer.drain()
            await _await_with_data(reader)
            writer.write(messages.Query("BEGIN").encode())
            await writer.drain()
            assert b"Z\x00\x00\x00\x05T" in await _await_with_data(reader)
            writer.write(
                _frontend_message(b"P", b"s1\x00SELECT 1\x00\x00\x00")
                + _frontend_message(b"B", b"p1\x00s1\x00" + b"\x00" * 6)
                + _frontend_message(b"S")
            )
            await writer.drain()
            assert b"Z\x00\x00\x00\x05T" in await _await_with_data(reader)
            assert closed == []
            writer.write(messages.Query("COMMIT").encode())
            await writer.drain()
            assert b"Z\x00\x00\x00\x05I" in await _await_with_data(reader)
            assert closed == ["p1"]
        finally:
            writer.close()
            await writer.wait_closed()


async def test_rollback_to_savepoint_keeps_transaction_portals():
    closed: list[str] = []

    class Simple(query.SimpleQueryHandler):
        async def do_query(self, q):
            return [_transaction_response(q)]

    class Extended(query.ExtendedQueryHandler):
        async def parse_statement(self, name, q, parameter_types):
            return query.PreparedStatement(name, q, parameter_types)

        async def describe_statement(self, statement):
            return query.DescribeStatementResponse([], [])

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            return query.Portal(name, statement)

        async def describe_portal(self, portal):
            return query.DescribePortalResponse([])

        async def do_query(self, portal, max_rows):
            if portal.statement.query.startswith("ROLLBACK TO"):
                return query.Response.execution("ROLLBACK")
            return query.Response.execution("SELECT")

        async def close_portal(self, name):
            closed.append(name)

    async with _running_server(Simple(), extended=Extended()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "tester"}).encode())
            await writer.drain()
            await _await_with_data(reader)
            writer.write(messages.Query("BEGIN").encode())
            await writer.drain()
            assert b"Z\x00\x00\x00\x05T" in await _await_with_data(reader)
            writer.write(
                _frontend_message(b"P", b"s1\x00SELECT 1\x00\x00\x00")
                + _frontend_message(b"B", b"p1\x00s1\x00" + b"\x00" * 6)
                + _frontend_message(b"P", b"save\x00ROLLBACK TO SAVEPOINT s\x00\x00\x00")
                + _frontend_message(b"B", b"p_save\x00save\x00" + b"\x00" * 6)
                + _frontend_message(b"E", b"p_save\x00\x00\x00\x00\x00")
                + _frontend_message(b"S")
            )
            await writer.drain()
            assert b"Z\x00\x00\x00\x05T" in await _await_with_data(reader)
            assert closed == []
            writer.write(
                _frontend_message(b"E", b"p1\x00\x00\x00\x00\x00") + _frontend_message(b"S")
            )
            await writer.drain()
            response = await _await_with_data(reader)
            assert b"Z\x00\x00\x00\x05T" in response
            assert b"SELECT" in response
            writer.write(messages.Query("COMMIT").encode())
            await writer.drain()
            assert b"Z\x00\x00\x00\x05I" in await _await_with_data(reader)
            assert sorted(closed) == ["p1", "p_save"]
            writer.write(
                _frontend_message(b"C", b"Ss1\x00")
                + _frontend_message(b"C", b"Ssave\x00")
                + _frontend_message(b"S")
            )
            await writer.drain()
            await _await_with_data(reader)
        finally:
            writer.close()
            await writer.wait_closed()


async def test_simple_query_batch_closes_portals_at_intermediate_commit():
    closed: list[str] = []

    class Simple(query.SimpleQueryHandler):
        async def do_query(self, q):
            if q == "COMMIT; BEGIN":
                return [
                    query.Response.execution("COMMIT", transaction="end"),
                    query.Response.execution("BEGIN", transaction="start"),
                ]
            return [_transaction_response(q)]

    class Extended(query.ExtendedQueryHandler):
        async def parse_statement(self, name, q, parameter_types):
            return query.PreparedStatement(name, q, parameter_types)

        async def describe_statement(self, statement):
            return query.DescribeStatementResponse([], [])

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            return query.Portal(name, statement)

        async def describe_portal(self, portal):
            return query.DescribePortalResponse([])

        async def do_query(self, portal, max_rows):
            return query.Response.execution("SELECT")

        async def close_portal(self, name):
            closed.append(name)

    async with _running_server(Simple(), extended=Extended()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "tester"}).encode())
            await writer.drain()
            await _await_with_data(reader)
            writer.write(messages.Query("BEGIN").encode())
            await writer.drain()
            assert b"Z\x00\x00\x00\x05T" in await _await_with_data(reader)
            writer.write(
                _frontend_message(b"P", b"s1\x00SELECT 1\x00\x00\x00")
                + _frontend_message(b"B", b"p1\x00s1\x00" + b"\x00" * 6)
                + _frontend_message(b"S")
            )
            await writer.drain()
            assert b"Z\x00\x00\x00\x05T" in await _await_with_data(reader)
            writer.write(messages.Query("COMMIT; BEGIN").encode())
            await writer.drain()
            assert b"Z\x00\x00\x00\x05T" in await _await_with_data(reader)
            assert closed == ["p1"]
            writer.write(
                _frontend_message(b"E", b"p1\x00\x00\x00\x00\x00") + _frontend_message(b"S")
            )
            await writer.drain()
            assert b"p1" in await _await_with_data(reader)
            writer.write(_frontend_message(b"C", b"Ss1\x00") + _frontend_message(b"S"))
            await writer.drain()
            await _await_with_data(reader)
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.parametrize("disconnect", ["socket", "server"])
async def test_session_closes_after_extended_resources(disconnect: str) -> None:
    closed: list[str] = []
    done = asyncio.Event()

    class Session(query.SimpleQueryHandler, query.ExtendedQueryHandler):
        async def do_query(self, q, max_rows=None):
            return []

        async def parse_statement(self, name, q, parameter_types):
            return query.PreparedStatement(name, q, parameter_types)

        async def describe_statement(self, statement):
            return query.DescribeStatementResponse([], [])

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            return query.Portal(name, statement)

        async def describe_portal(self, portal):
            return query.DescribePortalResponse([])

        async def close_portal(self, name):
            closed.append("portal")

        async def close_statement(self, name):
            closed.append("statement")

        def close(self):
            closed.append("session")
            done.set()

    class Factory(server.SessionFactory[Any]):
        async def open(self, login):
            return Session()

    async with _running_server(_DummyHandler(), session_factory=Factory()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(messages.Startup(parameters={"user": "tester"}).encode())
        await writer.drain()
        await _await_with_data(reader)
        writer.write(
            _frontend_message(b"P", b"s1\x00SELECT 1\x00\x00\x00")
            + _frontend_message(b"B", b"p1\x00s1\x00" + b"\x00" * 6)
            + _frontend_message(b"H")
        )
        await writer.drain()
        await _await_with_data(reader)
        if disconnect == "socket":
            writer.close()
            await writer.wait_closed()
            await asyncio.wait_for(done.wait(), 2)
    if disconnect == "server":
        await asyncio.wait_for(done.wait(), 2)
        writer.close()
        await writer.wait_closed()
    assert closed == ["portal", "statement", "session"]


@pytest.mark.parametrize("disconnect", ["socket", "server"])
@pytest.mark.parametrize("cancel_again", [False, True])
@pytest.mark.parametrize(
    "close_target,fail_close",
    [(None, False), ("portal", False), ("statement", False), ("portal", True), ("statement", True)],
)
async def test_server_cancellation_waits_for_statement_cleanup(
    disconnect: str, cancel_again: bool, close_target: str | None, fail_close: bool
) -> None:
    closed: list[str] = []
    attempts: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()
    done = asyncio.Event()

    class Session(query.SimpleQueryHandler, query.ExtendedQueryHandler):
        async def do_query(self, q, max_rows=None):
            return []

        async def parse_statement(self, name, q, parameter_types):
            return query.PreparedStatement(name, q, parameter_types)

        async def describe_statement(self, statement):
            return query.DescribeStatementResponse([], [])

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            return query.Portal(name, statement)

        async def describe_portal(self, portal):
            return query.DescribePortalResponse([])

        async def close_portal(self, name):
            attempts.append("portal")
            if close_target == "portal":
                started.set()
                await release.wait()
            closed.append("portal")
            if fail_close and close_target == "portal" and attempts.count("portal") == 1:
                raise RuntimeError("close portal failed")

        async def close_statement(self, name):
            attempts.append("statement")
            if close_target != "portal":
                started.set()
                await release.wait()
            closed.append("statement")
            if fail_close and close_target == "statement" and attempts.count("statement") == 1:
                raise RuntimeError("close statement failed")

        def close(self):
            closed.append("session")
            done.set()

    class Factory(server.SessionFactory[Any]):
        async def open(self, login):
            return Session()

    port = await _test_bind_ephemeral()
    serving = asyncio.create_task(
        server.serve(_DummyHandler(), f"127.0.0.1:{port}", session_factory=Factory())
    )
    await asyncio.sleep(0.05)
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(messages.Startup(parameters={"user": "tester"}).encode())
        await writer.drain()
        await _await_with_data(reader)
        writer.write(
            _frontend_message(b"P", b"s1\x00SELECT 1\x00\x00\x00")
            + _frontend_message(b"B", b"p1\x00s1\x00" + b"\x00" * 6)
            + _frontend_message(b"H")
        )
        await writer.drain()
        await _await_with_data(reader)
        if close_target is not None:
            target = b"Pp1\x00" if close_target == "portal" else b"Ss1\x00"
            writer.write(_frontend_message(b"C", target) + _frontend_message(b"H"))
            await writer.drain()
            await asyncio.wait_for(started.wait(), 2)
        if disconnect == "socket":
            writer.close()
            await writer.wait_closed()
        serving.cancel()
        await asyncio.wait_for(started.wait(), 2)
        assert not serving.done(), "serve returned before async statement cleanup completed"
        if cancel_again:
            serving.cancel()
            await asyncio.sleep(0)
            assert not serving.done(), "repeated cancellation interrupted cleanup"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(serving), 0.05)
        assert attempts == (["portal"] if close_target == "portal" else ["portal", "statement"])
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(serving, 2)
        await asyncio.wait_for(done.wait(), 2)
        writer.close()
        await writer.wait_closed()
    if fail_close and close_target == "portal":
        assert attempts == ["portal", "portal", "statement"]
        assert closed == ["portal", "portal", "statement", "session"]
    elif fail_close and close_target == "statement":
        assert attempts == ["portal", "statement", "statement"]
        assert closed == ["portal", "statement", "statement", "session"]
    else:
        assert attempts == ["portal", "statement"]
        assert closed == ["portal", "statement", "session"]


async def test_server_cancellation_does_not_interrupt_pending_cleanup() -> None:
    closed: list[str] = []
    portal_close_started = asyncio.Event()
    allow_portal_close = asyncio.Event()
    done = asyncio.Event()

    class Session(query.SimpleQueryHandler, query.ExtendedQueryHandler):
        async def do_query(self, q, max_rows=None):
            return []

        async def parse_statement(self, name, q, parameter_types):
            return query.PreparedStatement(name, q, parameter_types)

        async def describe_statement(self, statement):
            return query.DescribeStatementResponse([], [])

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            return query.Portal(name, statement)

        async def describe_portal(self, portal):
            return query.DescribePortalResponse([])

        async def close_portal(self, name):
            closed.append("portal")
            portal_close_started.set()
            await allow_portal_close.wait()

        async def close_statement(self, name):
            closed.append("statement")

        def close(self):
            closed.append("session")
            done.set()

    class Factory(server.SessionFactory[Any]):
        async def open(self, login):
            return Session()

    async with _running_server(_DummyHandler(), session_factory=Factory()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(messages.Startup(parameters={"user": "tester"}).encode())
        await writer.drain()
        await _await_with_data(reader)
        writer.write(
            _frontend_message(b"P", b"s1\x00SELECT 1\x00\x00\x00")
            + _frontend_message(b"B", b"p1\x00s1\x00" + b"\x00" * 6)
            + _frontend_message(b"H")
        )
        await writer.drain()
        await _await_with_data(reader)
        writer.close()
        await writer.wait_closed()
        await asyncio.wait_for(portal_close_started.wait(), 2)
        allow_portal_close.set()
    await asyncio.wait_for(done.wait(), 2)
    assert closed == ["portal", "statement", "session"]


async def test_extended_query_preserves_custom_parameter_oid():
    seen: list[int] = []

    class Extended(query.ExtendedQueryHandler):
        async def parse_statement(self, name, q, parameter_types):
            seen.extend(parameter_types)
            return query.PreparedStatement(name, q, parameter_types)

        async def describe_statement(self, statement):
            return query.DescribeStatementResponse([65000], [])

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            return query.Portal(name, statement)

        async def describe_portal(self, portal):
            return query.DescribePortalResponse([])

        async def do_query(self, portal, max_rows):
            return query.Response.empty()

    async with _running_server(_DummyHandler(), extended=Extended()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "tester"}).encode())
            await writer.drain()
            await _await_with_data(reader)
            writer.write(
                _frontend_message(
                    b"P", b"custom\x00SELECT $1\x00\x00\x01" + (65000).to_bytes(4, "big")
                )
                + _frontend_message(b"D", b"Scustom\x00")
                + _frontend_message(b"S")
            )
            await writer.drain()
            payload = await _await_with_data(reader)
            assert seen == [65000]
            assert b"t\x00\x00\x00\x0a\x00\x01" + (65000).to_bytes(4, "big") in payload
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.parametrize("mode", ["invalid-row", "async-error", "next-error"])
async def test_stream_errors_reach_the_client(mode: str) -> None:
    class BrokenNext:
        def __aiter__(self) -> BrokenNext:
            return self

        def __anext__(self) -> object:
            raise RuntimeError("broken next")

    class Streaming(query.SimpleQueryHandler):
        async def do_query(self, q: str) -> list[query.Response]:
            async def invalid_rows() -> AsyncIterator[list[object]]:
                yield [object()]

            async def failing_rows() -> AsyncIterator[list[bytes | None]]:
                if False:  # pragma: no cover - makes this an async generator
                    yield []
                raise RuntimeError("broken stream")

            rows: object
            if mode == "invalid-row":
                rows = invalid_rows()
            elif mode == "async-error":
                rows = failing_rows()
            else:
                rows = BrokenNext()
            return [
                query.Response.stream(
                    [query.FieldInfo("v")],
                    rows,  # type: ignore[arg-type]
                )
            ]

    async with _running_server(Streaming()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "tester"}).encode())
            await writer.drain()
            await _await_with_data(reader)
            writer.write(messages.Query("SELECT 1").encode())
            await writer.drain()
            payload = await _await_with_data(reader)
            assert b"E" in payload
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


@pytest.mark.parametrize("configured", [False, True])
async def test_extended_parse_errors_reach_the_client(configured: bool) -> None:
    class FailingExtended(query.ExtendedQueryHandler):
        async def parse_statement(
            self, name: str, q: str, parameter_types: list[int]
        ) -> query.PreparedStatement:
            raise errors.QueryCanceled("parse failed")

        async def describe_statement(
            self, statement: query.PreparedStatement
        ) -> query.DescribeStatementResponse:
            raise AssertionError("unreachable")

        async def bind_portal(
            self,
            name: str,
            statement: query.PreparedStatement,
            parameters: list[bytes | None],
            parameter_formats: list[int],
            result_formats: list[int],
        ) -> query.Portal:
            raise AssertionError("unreachable")

        async def describe_portal(self, portal: query.Portal) -> query.DescribePortalResponse:
            raise AssertionError("unreachable")

        async def do_query(self, portal: query.Portal, max_rows: int) -> query.Response:
            raise AssertionError("unreachable")

    extended = FailingExtended() if configured else None
    async with _running_server(_DummyHandler(), extended=extended) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "tester"}).encode())
            await writer.drain()
            await _await_with_data(reader)
            unnamed_parse = b"\x00SELECT 1\x00" + (0).to_bytes(2, "big")
            writer.write(_frontend_message(b"P", unnamed_parse) + _frontend_message(b"S"))
            await writer.drain()
            assert b"E" in await _await_with_data(reader)
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


# ---- cleartext authentication ---------------------------------------


class _StaticAuth(auth.AuthSource):
    """Test fixture: in-memory username -> password map.

    Raises `pywire.errors.InvalidPassword` when the user is unknown,
    which routes through `py_err_to_pywire` -> `PgWireError::InvalidPassword`
    -> SQLSTATE 28P01 on the wire.
    """

    def __init__(self, users: dict[str, bytes]) -> None:
        self.users = users

    async def get_password(self, login: auth.LoginInfo) -> auth.Password:
        try:
            return auth.Password(self.users[login.user or ""])
        except KeyError:
            raise errors.InvalidPassword(login.user or "") from None


class _ScramAuth(auth.AuthSource):
    async def get_password(self, login: auth.LoginInfo) -> auth.Password:
        salt = b"0123456789abcdef"
        salted = hashlib.pbkdf2_hmac("sha256", b"secret", salt, 4096)
        return auth.Password(salted, salt=salt)


async def test_trust_auth_method_ignores_configured_auth_source():
    async with _running_server(
        _DummyHandler(),
        auth_source=_StaticAuth({}),
        auth_method="trust",
    ) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "unknown"}).encode())
            await writer.drain()
            assert b"Z" in await _await_with_data(reader)
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


async def test_scram_tls_and_extended_fallback_with_psycopg():
    fixtures = Path(__file__).parent / "fixtures"
    tls = server.TLSConfig(
        str(fixtures / "server.crt"),
        str(fixtures / "server.key"),
    )

    class One(query.SimpleQueryHandler):
        async def do_query(self, q: str) -> list[query.Response]:
            return [
                query.Response.query(
                    [query.FieldInfo("one", type_id=23)],
                    [[b"1"]],
                )
            ]

    async with _running_server(
        One(),
        auth_source=_ScramAuth(),
        auth_method="scram-sha-256",
        tls=tls,
    ) as port:

        def connect_without_tls() -> None:
            psycopg.connect(
                f"host=127.0.0.1 port={port} user=alice password=secret sslmode=disable"
            ).close()

        with pytest.raises(psycopg.OperationalError):
            await asyncio.to_thread(connect_without_tls)

        def query_over_tls() -> list[tuple[int]]:
            with psycopg.connect(
                f"host=127.0.0.1 port={port} user=alice password=secret sslmode=require"
            ) as connection:
                return connection.execute("SELECT 1").fetchall()

        assert await asyncio.to_thread(query_over_tls) == [(1,)]


async def test_mutual_tls_exposes_sni_and_client_certificate(client_cert: str) -> None:
    fixtures = Path(__file__).parent / "fixtures"
    tls = server.TLSConfig(
        str(fixtures / "server.crt"),
        str(fixtures / "server.key"),
        client_ca=str(fixtures / "client-ca.crt"),
    )
    logins: list[auth.LoginInfo] = []

    class Recording(auth.AuthSource):
        async def get_password(self, login: auth.LoginInfo) -> auth.Password:
            logins.append(login)
            return auth.Password(b"secret")

    class One(query.SimpleQueryHandler):
        async def do_query(self, q: str) -> list[query.Response]:
            return [query.Response.query([query.FieldInfo("one", type_id=23)], [[b"1"]])]

    async with _running_server(One(), auth_source=Recording(), tls=tls) as port:
        base = f"host=localhost hostaddr=127.0.0.1 port={port} user=alice password=secret"

        def connect(extra: str) -> list[tuple[int]]:
            with psycopg.connect(f"{base} sslmode=require {extra}") as connection:
                return connection.execute("SELECT 1").fetchall()

        # Without a client certificate the TLS handshake is refused.
        with pytest.raises(psycopg.OperationalError):
            await asyncio.to_thread(connect, "")
        assert await asyncio.to_thread(connect, client_cert) == [(1,)]

    login = logins[-1]
    assert login.sni_server_name == "localhost"
    expected = ssl.PEM_cert_to_DER_cert((fixtures / "client.crt").read_text())
    assert login.client_certificates[0] == expected
    assert "1 certificate(s)" in repr(login)


async def test_serve_validates_client_ca() -> None:
    fixtures = Path(__file__).parent / "fixtures"
    with pytest.raises(ValueError, match="tls_client_ca requires"):
        _native_serve(_DummyHandler(), "127.0.0.1:1", tls_client_ca="ca.crt")
    with pytest.raises(OSError, match="TLS client CA"):
        await server.serve(
            _DummyHandler(),
            "127.0.0.1:1",
            tls=server.TLSConfig(
                str(fixtures / "server.crt"), str(fixtures / "server.key"), client_ca="missing.crt"
            ),
        )


async def test_cleartext_auth_accepts_correct_password():
    """Full happy-path: Startup -> AuthenticationCleartextPassword ->
    PasswordMessage -> AuthenticationOk + ReadyForQuery -> Query -> Row."""

    class Greeting(query.SimpleQueryHandler):
        async def do_query(self, q: str) -> list[query.Response]:
            return [
                query.Response.query(
                    fields=[query.FieldInfo("greeting", type_id=25)],
                    rows=[[b"hi"]],
                ),
            ]

    auth_source = _StaticAuth({"alice": b"hunter2"})
    async with _running_server(Greeting(), auth_source=auth_source) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            # Startup.
            writer.write(messages.Startup(parameters={"user": "alice"}).encode())
            await writer.drain()
            # Server should reply with AuthenticationCleartextPassword ('R' + length
            # + i32(3)). It does NOT send ReadyForQuery yet.
            auth_request = await _await_with_data(reader, timeout=1.0)
            assert auth_request[0:1] == b"R", (
                f"expected AuthenticationCleartextPassword, got: {auth_request!r}"
            )
            # Body of 'R' is i32(method); 3 means cleartext.
            assert auth_request[5:9] == b"\x00\x00\x00\x03"
            # No ReadyForQuery yet.
            assert b"Z" not in auth_request

            # Send PasswordMessage with the right password.
            writer.write(_password_message(b"hunter2"))
            await writer.drain()
            handshake = await _await_with_data(reader)
            assert b"Z" in handshake, f"expected ReadyForQuery after auth ok, got: {handshake!r}"

            # Now run a query.
            writer.write(messages.Query("SELECT 'hi'").encode())
            await writer.drain()
            response = await _await_with_data(reader)
            assert b"greeting" in response
            assert b"hi" in response
            assert b"Z" in response
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


async def test_cleartext_auth_rejects_wrong_password():
    """A wrong password should produce an ErrorResponse carrying
    SQLSTATE 28P01 (invalid_password). The server then closes the
    connection — i.e. we don't reach ReadyForQuery."""
    auth_source = _StaticAuth({"alice": b"hunter2"})
    async with _running_server(_DummyHandler(), auth_source=auth_source) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "alice"}).encode())
            await writer.drain()
            await _await_with_data(reader, timeout=1.0)  # auth request
            writer.write(_password_message(b"WRONG"))
            await writer.drain()
            payload = await _await_with_data(reader, timeout=1.0)
            assert b"E" in payload[:1] or b"E" in payload
            assert b"28P01" in payload, f"expected InvalidPassword SQLSTATE 28P01 in {payload!r}"
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


async def test_cleartext_auth_rejects_unknown_user():
    """An unknown user should land as InvalidPassword (we raise it from
    `_StaticAuth.get_password` on KeyError) — SQLSTATE 28P01."""
    auth_source = _StaticAuth({"alice": b"hunter2"})
    async with _running_server(_DummyHandler(), auth_source=auth_source) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "bob"}).encode())
            await writer.drain()
            await _await_with_data(reader, timeout=1.0)
            writer.write(_password_message(b"anything"))
            await writer.drain()
            payload = await _await_with_data(reader, timeout=1.0)
            assert b"E" in payload[:1] or b"E" in payload
            assert b"28P01" in payload
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
