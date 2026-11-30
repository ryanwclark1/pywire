"""Unix listeners use the same protocol handlers and shutdown path as TCP."""

from __future__ import annotations

import asyncio
import os
import socket
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
import pytest

from pywire.query import FieldInfo, Response, SimpleQueryHandler
from pywire.server import TLSConfig, UnixSocket, serve
from pywire.types import Type


class _Echo(SimpleQueryHandler):
    async def do_query(self, query: str) -> list[Response]:
        return [Response.query([FieldInfo("query", type_id=Type.TEXT)], [[query.encode()]])]


@pytest.mark.skipif(os.name == "nt", reason="Unix listeners are unavailable on Windows")
async def test_unix_listener_delivers_queries_and_removes_its_socket() -> None:
    # A short directory keeps the address under the Unix socket path limit.
    with TemporaryDirectory(prefix="pws-", dir="/tmp") as directory:
        path = Path(directory) / ".s.PGSQL.5432"
        task = asyncio.create_task(serve(_Echo(), UnixSocket(path)))
        try:
            async with asyncio.timeout(5):
                while not path.exists():
                    await asyncio.sleep(0.01)
            async with await psycopg.AsyncConnection.connect(
                host=directory, port=5432, user="test", sslmode="disable", autocommit=True
            ) as conn:
                cursor = await conn.execute("SELECT 'hello'", prepare=False)
                assert await cursor.fetchone() == ("SELECT 'hello'",)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not path.exists()


@pytest.mark.skipif(os.name == "nt", reason="Unix listeners are unavailable on Windows")
async def test_unix_listener_never_removes_a_preexisting_path() -> None:
    with TemporaryDirectory(prefix="pws-", dir="/tmp") as directory:
        path = Path(directory) / "socket"
        path.write_text("keep", encoding="utf-8")
        with pytest.raises(OSError, match="bind .* failed"):
            await serve(_Echo(), UnixSocket(path))
        assert path.read_text(encoding="utf-8") == "keep"


@pytest.mark.skipif(os.name == "nt", reason="Unix listeners are unavailable on Windows")
@pytest.mark.parametrize("is_socket", [False, True])
async def test_unix_listener_does_not_unlink_a_replacement(is_socket: bool) -> None:
    with TemporaryDirectory(prefix="pws-", dir="/tmp") as directory:
        path = Path(directory) / "socket"
        task = asyncio.create_task(serve(_Echo(), UnixSocket(path)))
        try:
            async with asyncio.timeout(5):
                while not path.exists():
                    await asyncio.sleep(0.01)
            replacement = Path(directory) / "replacement"
            if is_socket:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as other:
                    other.bind(str(replacement))
            else:
                replacement.write_text("keep", encoding="utf-8")
            original = replacement.stat().st_ino
            replacement.replace(path)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert path.stat().st_ino == original


async def test_unix_listener_rejects_tls_before_binding(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="TLS.*Unix"):
        await serve(_Echo(), UnixSocket(tmp_path / "socket"), tls=TLSConfig("cert.pem", "key.pem"))


@pytest.mark.skipif(os.name == "nt", reason="Unix listeners are unavailable on Windows")
async def test_unix_listener_preserves_short_relative_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with TemporaryDirectory(prefix="pws-", dir="/tmp") as directory:
        parent = Path(directory) / ("d" * 105)
        parent.mkdir()
        with monkeypatch.context() as paths:
            paths.chdir(parent)
            task = asyncio.create_task(serve(_Echo(), UnixSocket("sock")))
            try:
                async with asyncio.timeout(5):
                    while not Path("sock").exists():
                        await asyncio.sleep(0.01)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert not (parent / "sock").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Exercise Linux filesystem bytes")
async def test_unix_listener_preserves_filesystem_bytes() -> None:
    with TemporaryDirectory(prefix="pws-", dir="/tmp") as directory:
        path = Path(directory) / os.fsdecode(b"sock-\xff")
        task = asyncio.create_task(serve(_Echo(), UnixSocket(path)))
        try:
            async with asyncio.timeout(5):
                while not path.exists():
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not path.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows-specific transport capability")
async def test_unix_listener_reports_unavailable_platform(tmp_path: Path) -> None:
    with pytest.raises(NotImplementedError, match="Unix"):
        await serve(_Echo(), UnixSocket(tmp_path / "socket"))
