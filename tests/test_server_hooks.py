"""Server hook ordering, cancellation routing and error recovery on the wire."""

from __future__ import annotations

import asyncio

import psycopg
import pytest

from pywire import auth, errors, messages, query
from tests.test_scram_verifier import Verifiers, make_verifier
from tests.test_server import _DummyHandler, _running_server, _StaticAuth
from tests.test_server_push import _receive


def _login(port: int, *, password: str = "", dbname: str = "alice") -> None:
    with psycopg.connect(
        host="127.0.0.1",
        port=port,
        user="alice",
        password=password,
        dbname=dbname,
        sslmode="disable",
        connect_timeout=5,
    ):
        pass


@pytest.mark.parametrize("method", ["cleartext", "scram-sha-256-verifier"])
async def test_authorization_only_runs_after_password_verification(method: str) -> None:
    logins: list[str | None] = []
    seen_errors: list[tuple[str, str]] = []

    async def authorize(login: auth.LoginInfo) -> None:
        logins.append(login.user)
        raise errors.UserError(errors.ErrorInfo("ERROR", "42501", "policy denied"))

    async def redact(login: auth.LoginInfo, error: errors.ErrorInfo) -> str:
        seen_errors.append((error.code, error.severity))
        return "login failed"

    source = (
        _StaticAuth({"alice": b"correct"})
        if method == "cleartext"
        else Verifiers({"alice": make_verifier("correct")})
    )
    async with _running_server(
        _DummyHandler(),
        auth_method=method,
        auth_source=source,
        on_startup=authorize,
        on_error=redact,
    ) as port:
        for password, expected_calls in [("wrong", []), ("correct", ["alice"])]:
            with pytest.raises(psycopg.OperationalError, match="FATAL:.*login failed"):
                await asyncio.to_thread(_login, port, password=password)
            assert logins == expected_calls
    assert seen_errors == [("28P01", "FATAL"), ("42501", "FATAL")]


async def test_cancel_observer_only_receives_matched_pid_after_routing() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    observed: list[int] = []
    called = asyncio.Event()

    class Slow(query.SimpleQueryHandler):
        async def do_query(self, query_text: str) -> list[query.Response]:
            started.set()
            await release.wait()
            return []

    async def observe(pid: int) -> None:
        observed.append(pid)
        called.set()

    async with _running_server(Slow(), on_cancel=observe) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "alice"}).encode())
            key = None
            while not isinstance((message := await _receive(reader)), messages.ReadyForQuery):
                if isinstance(message, messages.BackendKeyData):
                    key = message
            assert key is not None
            writer.write(messages.Query("slow").encode())
            await asyncio.wait_for(started.wait(), 3)
            for secret in [bytes(b ^ 255 for b in key.secret_key), key.secret_key]:
                cr, cw = await asyncio.open_connection("127.0.0.1", port)
                try:
                    cw.write(messages.CancelRequest(key.pid, secret).encode())
                    await cw.drain()
                    assert await asyncio.wait_for(cr.read(), 3) == b""
                finally:
                    cw.close()
                    await cw.wait_closed()
            await asyncio.wait_for(called.wait(), 3)
            assert observed == [key.pid]
            response = await _receive(reader)
            assert isinstance(response, messages.ErrorResponse)
            assert (ord("C"), "57014") in response.fields
            assert isinstance(await _receive(reader), messages.ReadyForQuery)
        finally:
            release.set()
            writer.close()
            await writer.wait_closed()


async def test_startup_errors_promote_both_severities() -> None:
    async def reject(login: auth.LoginInfo) -> None:
        raise errors.UserError(
            errors.ErrorInfo("ERROR", "42501", "denied", severity_nonlocalized="ERROR")
        )

    async with _running_server(_DummyHandler(), on_startup=reject) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "alice"}).encode())
            await writer.drain()
            response = await _receive(reader)
            assert isinstance(response, messages.ErrorResponse)
            assert (ord("S"), "FATAL") in response.fields
            assert (ord("V"), "FATAL") in response.fields
            assert await asyncio.wait_for(reader.read(1), 3) == b""
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.parametrize("replacement", [None, "public message", "invalid\0field"])
async def test_error_rewrite_preserves_sqlstate_fields_and_recovery(
    replacement: str | None,
) -> None:
    class Fail(query.SimpleQueryHandler):
        async def do_query(self, query_text: str) -> list[query.Response]:
            raise errors.UserError(errors.ErrorInfo("ERROR", "22023", "original", hint="fix it"))

    async def handle(login: auth.LoginInfo, error: errors.ErrorInfo) -> str | None:
        assert login.user == "alice"
        assert (error.code, error.message) == ("22023", "original")
        return replacement

    def check_errors(port: int) -> None:
        with psycopg.connect(
            host="127.0.0.1",
            port=port,
            user="alice",
            sslmode="disable",
            autocommit=True,
            connect_timeout=5,
        ) as conn:
            for _ in range(2):
                with pytest.raises(psycopg.errors.InvalidParameterValue) as exc:
                    conn.execute("bad", prepare=False)
                assert exc.value.diag.message_primary == (
                    replacement if replacement == "public message" else "original"
                )
                assert exc.value.diag.message_hint == "fix it"

    async with _running_server(Fail(), on_error=handle) as port:
        await asyncio.to_thread(check_errors, port)


async def test_startup_hook_precedes_session_creation() -> None:
    from pywire.server import SessionFactory

    events: list[tuple[str, str | None]] = []

    async def authorize(login: auth.LoginInfo) -> None:
        events.append(("authorize", login.database))

    class Factory(SessionFactory[_DummyHandler]):
        async def open(self, login: auth.LoginInfo) -> _DummyHandler:
            events.append(("open", login.user))
            return _DummyHandler()

    async with _running_server(
        _DummyHandler(), session_factory=Factory(), on_startup=authorize
    ) as port:
        await asyncio.to_thread(_login, port, dbname="example")
    assert events == [("authorize", "example"), ("open", "alice")]


async def test_failed_observers_keep_original_responses(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    failures: list[BaseException] = []
    monkeypatch.setattr(sys, "unraisablehook", lambda result: failures.append(result.exc_value))
    observed = asyncio.Event()

    async def fail_cancel(pid: int) -> None:
        observed.set()
        raise RuntimeError("cancel observer")

    async def fail_error(login: auth.LoginInfo, info: errors.ErrorInfo) -> None:
        raise RuntimeError("error observer")

    class Fail(query.SimpleQueryHandler):
        async def do_query(self, query_text: str) -> list[query.Response]:
            raise errors.UserError(errors.ErrorInfo("FATAL", "XX001", "original failure"))

    async with _running_server(Fail(), on_cancel=fail_cancel, on_error=fail_error) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "alice"}).encode())
            key = None
            while not isinstance((message := await _receive(reader)), messages.ReadyForQuery):
                if isinstance(message, messages.BackendKeyData):
                    key = message
            assert key is not None
            cr, cw = await asyncio.open_connection("127.0.0.1", port)
            try:
                cw.write(messages.CancelRequest(key.pid, key.secret_key).encode())
                assert await asyncio.wait_for(cr.read(), 3) == b""
                await asyncio.wait_for(observed.wait(), 3)
            finally:
                cw.close()
                await cw.wait_closed()
            writer.write(messages.Query("bad").encode())
            response = await _receive(reader)
            assert isinstance(response, messages.ErrorResponse)
            assert dict(response.fields) == {
                ord("S"): "FATAL",
                ord("C"): "XX001",
                ord("M"): "original failure",
            }
            assert await asyncio.wait_for(reader.read(), 3) == b""
        finally:
            writer.close()
            await writer.wait_closed()
    assert sorted(str(error) for error in failures) == ["cancel observer", "error observer"]


async def test_invalid_authorization_result_denies_login() -> None:
    async def invalid_result(login: auth.LoginInfo) -> bool:
        return False

    async with _running_server(
        _DummyHandler(),
        on_startup=invalid_result,  # type: ignore[arg-type]
    ) as port:
        with pytest.raises(psycopg.OperationalError, match="FATAL:.*on_startup must return None"):
            await asyncio.to_thread(_login, port)
