"""Exercise the pgwire client through live PostgreSQL protocol connections."""

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

import pywire
from pywire import errors, messages, query
from tests.test_server import _running_server

unix = pytest.mark.skipif(sys.platform == "win32", reason="upstream client transport is Unix-only")


class Echo(query.SimpleQueryHandler):
    async def do_query(self, sql: str) -> list[query.Response]:
        if sql == "error":
            raise errors.UserError(errors.ErrorInfo("ERROR", "22000", "requested failure"))
        return [query.Response.query([query.FieldInfo("echo", type_id=25)], [[sql.encode()]])]


def dsn(port: int) -> str:
    return f"host=127.0.0.1 port={port} user=tester dbname=test sslmode=disable"


@unix
async def test_client_owns_results_and_recovers_after_database_error():
    assert hasattr(pywire, "client")
    async with _running_server(Echo()) as port:
        async with await pywire.client.connect(dsn(port)) as conn:
            assert conn.transaction_status == messages.TransactionStatus.Idle
            assert conn.server_parameters
            with pytest.raises(pywire.client.DatabaseError) as exc:
                await conn.simple_query("error")
            assert exc.value.info.code == "22000"
            (result,) = await conn.simple_query("hello")
        assert result.fields[0].name == "echo"
        assert result.fields[0].type_id == 25
        assert result.rows == [(b"hello",)]
        assert result.tag == "SELECT 1"
        with pytest.raises(ConnectionError):
            await conn.simple_query("again")
        await conn.close()


@unix
async def test_raw_query_returns_typed_messages():
    async with _running_server(Echo()) as port:
        async with await pywire.client.connect(dsn(port)) as conn:
            await conn.send(messages.Query("raw"))
            assert isinstance(await conn.receive(), messages.RowDescription)
            assert isinstance(await conn.receive(), messages.DataRow)
            assert isinstance(await conn.receive(), messages.CommandComplete)
            assert isinstance(await conn.receive(), messages.ReadyForQuery)


@unix
async def test_native_client_rejects_invalid_wire_inputs() -> None:
    native = pytest.importorskip("pywire._pywire.client")
    with pytest.raises(ValueError):
        await native.connect(dsn(1), [b"invalid certificate DER"])

    async with _running_server(Echo()) as port:
        conn = await native.connect(dsn(port), [])
        try:
            with pytest.raises(ValueError, match="expected one complete frontend message"):
                await conn.send(b"")
            query_frame = messages.Query("raw").encode()
            with pytest.raises(ValueError, match="expected one complete frontend message"):
                await conn.send(query_frame + query_frame)
            await conn.send(query_frame)
            assert isinstance(await conn.receive(), messages.RowDescription)
        finally:
            await conn.close()


@unix
async def test_cancel_uses_independent_connection():
    started = asyncio.Event()

    class Slow(Echo):
        async def do_query(self, sql: str) -> list[query.Response]:
            if sql == "slow":
                started.set()
                await asyncio.sleep(30)
            return await super().do_query(sql)

    async with _running_server(Slow()) as port:
        async with await pywire.client.connect(dsn(port)) as conn:
            pending = asyncio.create_task(conn.simple_query("slow"))
            await asyncio.wait_for(started.wait(), timeout=3)
            await asyncio.wait_for(conn.cancel(), timeout=3)
            with pytest.raises(pywire.client.DatabaseError) as exc:
                await asyncio.wait_for(pending, timeout=3)
            assert exc.value.info.code == "57014"
            assert (await conn.simple_query("ok"))[0].rows == [(b"ok",)]


@pytest.mark.skipif(
    not os.getenv("PYWIRE_TEST_POSTGRES_DSN"), reason="set PYWIRE_TEST_POSTGRES_DSN"
)
@unix
async def test_real_postgres_extended_query_and_transaction_state():
    async with await pywire.client.connect(os.environ["PYWIRE_TEST_POSTGRES_DSN"]) as conn:
        assert (await conn.prepare("")).fields == []
        await conn.bind()
        assert await conn.execute() == pywire.client.Execution(None, [], False)
        await conn.simple_query("BEGIN")
        assert conn.transaction_status == messages.TransactionStatus.Transaction
        prepared = await conn.prepare("SELECT $1::int4 AS n", name="s")
        assert prepared.parameter_types == [23]
        assert (await conn.describe("statement", "s")).fields[0].name == "n"
        await conn.bind("s", [b"41"], portal="p", result_formats=[1])
        assert (await conn.describe("portal", "p")).fields[0].format_code == 1
        result = await conn.execute("p")
        assert result.rows == [(b"\x00\x00\x00)",)]
        assert not result.suspended
        await conn.close_target("portal", "p")
        await conn.close_target("statement", "s")
        await conn.simple_query("ROLLBACK")


async def test_windows_reports_upstream_transport_limitation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pywire.client, "sys", SimpleNamespace(platform="win32"))
    with pytest.raises(NotImplementedError, match="Unix"):
        await pywire.client.connect("")


@unix
async def test_task_cancellation_closes_busy_connection_but_leaves_queued_connection_usable():
    started = asyncio.Event()
    release = asyncio.Event()

    class Block(Echo):
        async def do_query(self, sql: str) -> list[query.Response]:
            if sql == "wait":
                started.set()
                await release.wait()
            return await super().do_query(sql)

    async with _running_server(Block()) as port:
        async with await pywire.client.connect(dsn(port)) as conn:
            running = asyncio.create_task(conn.simple_query("wait"))
            await asyncio.wait_for(started.wait(), 3)
            waiting = asyncio.create_task(conn.simple_query("queued"))
            await asyncio.sleep(0)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            release.set()
            assert (await running)[0].rows == [(b"wait",)]
            started.clear()
            release.clear()
            running = asyncio.create_task(conn.simple_query("wait"))
            await asyncio.wait_for(started.wait(), 3)
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
            with pytest.raises(ConnectionError):
                await asyncio.wait_for(conn.simple_query("again"), timeout=3)
            with pytest.raises(ConnectionError):
                await conn.cancel()
            release.set()


@unix
async def test_extended_client_preserves_oids_formats_nulls_and_suspension():
    class Extended(query.ExtendedQueryHandler):
        async def parse_statement(self, name, sql, parameter_types):
            return query.PreparedStatement(name, sql, parameter_types)

        async def describe_statement(self, statement):
            return query.DescribeStatementResponse([91842], [query.FieldInfo("n", type_id=23)])

        async def bind_portal(self, name, statement, parameters, parameter_formats, result_formats):
            assert parameters == [b"\x00\x00\x00\x17", None]
            assert parameter_formats == [1, 1]
            assert result_formats == [1]
            return query.Portal(name, statement, parameters, parameter_formats, result_formats)

        async def describe_portal(self, portal):
            return query.DescribePortalResponse([query.FieldInfo("n", type_id=23, format=1)])

        async def do_query(self, portal, max_rows):
            return query.Response.query(
                [query.FieldInfo("n", type_id=23, format=1)], [[portal.parameters[0]], [None]]
            )

    async with _running_server(Echo(), extended=Extended()) as port:
        async with await pywire.client.connect(dsn(port)) as conn:
            assert conn.protocol_version in {(3, 0), (3, 2)}
            assert (await conn.prepare("rows", name="s")).parameter_types == [91842]
            assert (await conn.describe("statement", "s")).parameter_types == [91842]
            await conn.bind(
                "s",
                [b"\x00\x00\x00\x17", None],
                portal="p",
                parameter_formats=[1],
                result_formats=[1],
            )
            assert (await conn.describe("portal", "p")).fields[0].format_code == 1
            first = await conn.execute("p", max_rows=1)
            assert first.suspended
            assert first.rows == [(b"\x00\x00\x00\x17",)]
            last = await conn.execute("p")
            assert not last.suspended
            assert last.rows == [(None,)]
            await conn.close_target("statement", "s")
            with pytest.raises(ValueError, match="target"):
                await conn.describe("wrong")  # type: ignore[arg-type]


@unix
async def test_tls_verifies_server_certificate_and_hostname(tmp_path: Path) -> None:
    # The server fixtures predate SAN hostname verification. Mint a local CA and a
    # short-lived localhost certificate to exercise rustls' complete trust check.
    config = tmp_path / "cert.cnf"
    config.write_text(
        "[req]\ndistinguished_name=dn\nprompt=no\n[dn]\nCN=localhost\n"
        "[ca]\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign\n"
        "[server]\nbasicConstraints=critical,CA:FALSE\nsubjectAltName=DNS:localhost\n"
        "extendedKeyUsage=serverAuth\n"
    )

    def openssl(*args: str) -> None:
        subprocess.run(["openssl", *args], cwd=tmp_path, capture_output=True, check=True)

    openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        "ca.key",
        "-out",
        "ca.crt",
        "-days",
        "1",
        "-subj",
        "/CN=Test CA",
        "-config",
        "cert.cnf",
        "-extensions",
        "ca",
    )
    openssl(
        "req",
        "-new",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        "server.key",
        "-out",
        "server.csr",
        "-config",
        "cert.cnf",
    )
    openssl(
        "x509",
        "-req",
        "-in",
        "server.csr",
        "-CA",
        "ca.crt",
        "-CAkey",
        "ca.key",
        "-CAcreateserial",
        "-out",
        "server.crt",
        "-days",
        "1",
        "-extfile",
        "cert.cnf",
        "-extensions",
        "server",
    )
    tls = pywire.server.TLSConfig(str(tmp_path / "server.crt"), str(tmp_path / "server.key"))
    async with _running_server(Echo(), tls=tls) as port:
        secure = f"host=localhost hostaddr=127.0.0.1 port={port} user=tester sslmode=require"
        async with await pywire.client.connect(secure, cafile=tmp_path / "ca.crt") as conn:
            assert (await conn.simple_query("verified"))[0].rows == [(b"verified",)]
        with pytest.raises(OSError):
            await pywire.client.connect(secure)
        with pytest.raises(OSError):
            await pywire.client.connect(
                secure.replace("host=localhost ", ""), cafile=tmp_path / "ca.crt"
            )


@unix
async def test_rejects_invalid_dsn_and_unsupported_direct_tls():
    with pytest.raises(ValueError, match="unknown config"):
        await pywire.client.connect("missingopt=value")
    with pytest.raises(ValueError, match="direct TLS"):
        await pywire.client.connect("host=localhost sslnegotiation=direct sslmode=require")


def test_database_error_preserves_diagnostics():
    info = errors.ErrorInfo("ERROR", "22000", "bad value", hint="try again")
    exc = pywire.client.DatabaseError(info)
    assert exc.info is info
    assert str(exc) == "22000: bad value"


Peer = Callable[[bytes, asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


@asynccontextmanager
async def scripted_peer(reply: Peer) -> AsyncIterator[int]:
    """Handle a complete startup or cancel packet and let each test drive its peer."""

    async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            size = int.from_bytes(await reader.readexactly(4), "big")
            request = await reader.readexactly(size - 4)
            await reply(request, reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(accept, "127.0.0.1", 0) as listener:
        yield int(listener.sockets[0].getsockname()[1])


@unix
@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (b"", EOFError),
        (messages.Authentication("sasl", mechanisms=["EXTERNAL"]).encode(), errors.AuthError),
        (messages.Query("wrong direction").encode(), errors.InvalidMessageType),
    ],
)
async def test_client_reports_startup_failures(reply: bytes, error: type[BaseException]) -> None:
    async def startup(_: bytes, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(reply)
        await writer.drain()

    async with scripted_peer(startup) as port:
        with pytest.raises(error):
            await pywire.client.connect(dsn(port))


@unix
@pytest.mark.parametrize(
    "unexpected",
    [
        messages.Authentication("ok"),
        messages.BackendKeyData(123, b"1234"),
        messages.ReadyForQuery(messages.TransactionStatus.Idle),
    ],
)
async def test_rejects_startup_handshake_on_cancel_socket(
    unexpected: messages.BackendMessage,
) -> None:
    async def reply(req: bytes, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if req[:4] == bytes.fromhex("04d2162e"):
            writer.write(unexpected.encode())
            await writer.drain()
        else:
            writer.write(
                messages.Authentication("ok").encode()
                + messages.BackendKeyData(123, b"1234").encode()
                + messages.ReadyForQuery(messages.TransactionStatus.Idle).encode()
            )
            await writer.drain()
            await reader.read()

    async with scripted_peer(reply) as port:
        async with await pywire.client.connect(dsn(port)) as conn:
            with pytest.raises(errors.Error, match="(Unexpected remote|unexpected startup)"):
                await conn.cancel()


@unix
async def test_raw_receive_updates_server_parameters_without_discarding_the_message():
    notification = messages.NotificationResponse(123, "channel", "value")

    async def reply(_: bytes, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(
            messages.Authentication("ok").encode()
            + messages.ReadyForQuery(messages.TransactionStatus.Idle).encode()
            + messages.ParameterStatus("application_name", "changed").encode()
            + notification.encode()
        )
        await writer.drain()
        await reader.read()

    async with scripted_peer(reply) as port:
        async with await pywire.client.connect(dsn(port)) as conn:
            assert await conn.receive() == messages.ParameterStatus("application_name", "changed")
            assert conn.server_parameters["application_name"] == "changed"
            assert await conn.receive() == notification
            assert conn.drain_notifications() == ([], 0)


@unix
@pytest.mark.parametrize(
    "outcome", ["ready", "eof", "unexpected", "recoverable_error", "execute_error"]
)
async def test_empty_extended_execution_waits_for_sync(outcome: str) -> None:
    ready = messages.ReadyForQuery(messages.TransactionStatus.Idle)
    notification = messages.NotificationResponse(123, "channel", "before bind complete")
    failed = messages.ErrorResponse(
        [(ord("S"), "ERROR"), (ord("C"), "40001"), (ord("M"), "serialization failure")]
    )
    synced = asyncio.Event()

    async def reply(_: bytes, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(messages.Authentication("ok").encode() + ready.encode())
        await writer.drain()
        binding = messages.Bind().encode() + messages.Flush().encode()
        assert await reader.readexactly(len(binding)) == binding
        writer.write(notification.encode() + messages.BindComplete().encode())
        await writer.drain()
        execute = messages.Execute("").encode() + messages.Flush().encode()
        assert await reader.readexactly(len(execute)) == execute
        first_reply = failed if outcome == "execute_error" else messages.EmptyQueryResponse()
        writer.write(first_reply.encode())
        await writer.drain()
        sync = messages.Sync().encode()
        assert await reader.readexactly(len(sync)) == sync
        synced.set()
        if outcome == "eof":
            return
        if outcome == "unexpected":
            writer.write(messages.BindComplete().encode())
            await writer.drain()
            await reader.read()
            return
        if outcome == "recoverable_error":
            writer.write(failed.encode())
        elif outcome == "ready":
            writer.write(
                messages.NoticeResponse([(ord("M"), "empty statement")]).encode()
                + messages.ParameterStatus("application_name", "synchronized").encode()
            )
        writer.write(ready.encode())
        await writer.drain()
        following = messages.Query("next").encode()
        assert await reader.readexactly(len(following)) == following
        writer.write(messages.CommandComplete("SELECT 0").encode() + ready.encode())
        await writer.drain()
        await reader.read()

    async with scripted_peer(reply) as port:
        async with await pywire.client.connect(dsn(port)) as conn:
            async with asyncio.timeout(3):
                await conn.bind()
                if outcome == "eof":
                    with pytest.raises(EOFError):
                        await conn.execute()
                elif outcome == "unexpected":
                    with pytest.raises(errors.Error, match="Unexpected remote"):
                        await conn.execute()
                elif outcome in {"recoverable_error", "execute_error"}:
                    with pytest.raises(pywire.client.DatabaseError) as exc:
                        await conn.execute()
                    assert exc.value.info.code == "40001"
                    assert (await conn.simple_query("next"))[0].tag == "SELECT 0"
                else:
                    assert await conn.execute() == pywire.client.Execution(None, [], False)
                    assert conn.server_parameters["application_name"] == "synchronized"
                    assert (await conn.simple_query("next"))[0].tag == "SELECT 0"
                assert synced.is_set()
                assert conn.drain_notifications() == ([notification], 0)


@unix
async def test_client_notifications_keep_latest_messages_and_report_overflow() -> None:
    ready = messages.ReadyForQuery(messages.TransactionStatus.Idle)
    sent = [messages.NotificationResponse(123, "channel", str(i)) for i in range(260)]

    async def reply(_: bytes, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(messages.Authentication("ok").encode() + ready.encode())
        await writer.drain()
        await reader.read(4096)
        writer.write(
            b"".join(message.encode() for message in sent)
            + messages.CommandComplete("SELECT 0").encode()
            + ready.encode()
        )
        await writer.drain()
        await reader.read()

    async with scripted_peer(reply) as port:
        async with await pywire.client.connect(dsn(port)) as conn:
            async with asyncio.timeout(3):
                assert (await conn.simple_query("query"))[0].tag == "SELECT 0"
                assert conn.drain_notifications() == (sent[-256:], 4)
                assert conn.drain_notifications() == ([], 0)


@unix
async def test_empty_and_command_only_results():
    class Batch(query.SimpleQueryHandler):
        async def do_query(self, sql: str) -> list[query.Response]:
            return [query.Response.empty(), query.Response.execution("CHECKPOINT")]

    async with _running_server(Batch()) as port:
        async with await pywire.client.connect(dsn(port)) as conn:
            empty, command = await conn.simple_query("batch")
            assert empty.tag is None and empty.rows == []
            assert command.tag == "CHECKPOINT" and command.fields == []


@unix
@pytest.mark.parametrize("operation", ["simple", "prepare", "bind"])
@pytest.mark.parametrize("severity", ["ERROR", "FATAL", "PANIC"])
async def test_database_error_followed_by_disconnect_invalidates_connection(
    operation: str, severity: str
) -> None:
    request = {
        "simple": messages.Query("query").encode(),
        "prepare": (
            messages.Parse("query").encode()
            + messages.Describe("S").encode()
            + messages.Sync().encode()
        ),
        "bind": messages.Bind().encode() + messages.Flush().encode(),
    }[operation]

    async def reply(_: bytes, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(
            messages.Authentication("ok").encode()
            + messages.ReadyForQuery(messages.TransactionStatus.Idle).encode()
        )
        await writer.drain()
        assert await reader.readexactly(len(request)) == request
        writer.write(
            messages.ErrorResponse(
                [(ord("S"), severity), (ord("C"), "08006"), (ord("M"), "backend stopping")]
            ).encode()
        )
        await writer.drain()
        if severity in {"FATAL", "PANIC"}:
            # A fatal response invalidates the connection immediately, even if the
            # peer hasn't closed its socket yet.
            await reader.read()

    async with scripted_peer(reply) as port:
        async with await pywire.client.connect(dsn(port)) as conn:
            with pytest.raises(pywire.client.DatabaseError) as exc:
                async with asyncio.timeout(1):
                    if operation == "simple":
                        await conn.simple_query("query")
                    elif operation == "prepare":
                        await conn.prepare("query")
                    else:
                        await conn.bind()
            assert exc.value.info.code == "08006"
            assert exc.value.info.severity == severity
            with pytest.raises(ConnectionError):
                await conn.simple_query("next")


@unix
@pytest.mark.parametrize("outcome", ["disconnect", "unexpected", "complete", "localized_fatal"])
async def test_simple_query_reports_transport_and_out_of_band_messages(outcome: str) -> None:
    ready = messages.ReadyForQuery(messages.TransactionStatus.Idle)

    async def reply(_: bytes, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(messages.Authentication("ok").encode() + ready.encode())
        await writer.drain()
        await reader.read(4096)
        if outcome == "disconnect":
            return
        if outcome == "unexpected":
            writer.write(messages.ParseComplete().encode())
        elif outcome == "localized_fatal":
            writer.write(
                messages.ErrorResponse(
                    [
                        (ord("S"), "fatal traducido"),
                        (ord("V"), "FATAL"),
                        (ord("C"), "08006"),
                        (ord("M"), "disconnected"),
                    ]
                ).encode()
            )
        else:
            writer.write(
                messages.ParameterStatus("application_name", "updated").encode()
                + messages.NoticeResponse([(ord("M"), "info")]).encode()
                + messages.CommandComplete("SET").encode()
                + ready.encode()
            )
        await writer.drain()
        await reader.read()

    async with scripted_peer(reply) as port:
        async with await pywire.client.connect(dsn(port)) as conn:
            async with asyncio.timeout(2):
                if outcome == "disconnect":
                    with pytest.raises(EOFError):
                        await conn.simple_query("command")
                elif outcome == "unexpected":
                    with pytest.raises(errors.Error, match="Unexpected remote"):
                        await conn.simple_query("command")
                elif outcome == "localized_fatal":
                    with pytest.raises(pywire.client.DatabaseError):
                        await conn.simple_query("command")
                    with pytest.raises(ConnectionError):
                        await conn.cancel()
                else:
                    assert (await conn.simple_query("command"))[0].tag == "SET"
                    assert conn.server_parameters["application_name"] == "updated"
