"""Exercise the pgwire client through live PostgreSQL protocol connections."""

import asyncio
import os
import subprocess
import sys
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
