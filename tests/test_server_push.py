"""Server-pushed protocol messages follow the connection that queued them."""

from __future__ import annotations

import asyncio
import contextlib
from typing import cast

import pytest

from pywire import auth, errors, messages, query, server
from pywire.query import Response
from pywire.session import SessionConnection
from tests.test_server import _running_server


class _Empty(query.SimpleQueryHandler):
    async def do_query(self, query: str) -> list[Response]:
        return [Response.execution("SELECT", rows=0)]


class _Factory(server.SessionFactory[_Empty]):
    def __init__(self) -> None:
        self.connections: dict[str, SessionConnection] = {}

    async def open(self, login: auth.LoginInfo) -> _Empty:
        return _Empty()

    async def open_with_connection(
        self, login: auth.LoginInfo, connection: SessionConnection
    ) -> _Empty:
        assert login.user is not None
        self.connections[login.user] = connection
        return await self.open(login)


async def _receive(reader: asyncio.StreamReader) -> messages.BackendMessage:
    async with asyncio.timeout(5):
        header = await reader.readexactly(5)
        size = int.from_bytes(header[1:], "big") - 4
        body = await reader.readexactly(size)
    decoded = messages.decode_backend(header + body)
    assert decoded is not None
    return decoded[0]


async def _connect(port: int, user: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(messages.Startup(parameters={"user": user}).encode())
    await writer.drain()
    while not isinstance(await _receive(reader), messages.ReadyForQuery):
        pass
    return reader, writer


async def test_pushes_to_the_selected_idle_session() -> None:
    factory = _Factory()
    notice = messages.NoticeResponse([(ord("M"), "a notice for alice")])
    notification = messages.NotificationResponse(123, "updates", "for bob")
    parameter = messages.ParameterStatus("application_name", "test")
    async with _running_server(_Empty(), session_factory=factory) as port:
        alice, alice_writer = await _connect(port, "alice")
        bob, bob_writer = await _connect(port, "bob")
        try:
            factory.connections["alice"].send(notice)
            factory.connections["bob"].send(notification)
            factory.connections["alice"].send(parameter)
            assert await _receive(alice) == notice
            assert await _receive(bob) == notification
            assert await _receive(alice) == parameter
            alice_writer.write(messages.Query("SELECT 1").encode())
            await alice_writer.drain()
            assert isinstance(await _receive(alice), messages.CommandComplete)
            assert isinstance(await _receive(alice), messages.ReadyForQuery)
        finally:
            alice_writer.close()
            bob_writer.close()
            await alice_writer.wait_closed()
            await bob_writer.wait_closed()

    with pytest.raises(ConnectionError):
        factory.connections["alice"].send(notice)


async def test_push_queue_has_a_limit() -> None:
    notice = messages.NoticeResponse([(ord("M"), "buffered")])

    class Buffered(_Factory):
        async def open_with_connection(
            self, login: auth.LoginInfo, connection: SessionConnection
        ) -> _Empty:
            for _ in range(64):
                connection.send(notice)
            with pytest.raises(BufferError):
                connection.send(notice)
            with pytest.raises(TypeError):
                connection.send(messages.Query("SELECT 1"))  # type: ignore[arg-type]
            return await super().open_with_connection(login, connection)

    async with _running_server(_Empty(), session_factory=Buffered()) as port:
        reader, writer = await _connect(port, "alice")
        try:
            for _ in range(64):
                assert await _receive(reader) == notice
        finally:
            writer.close()
            await writer.wait_closed()


async def test_oversized_push_leaves_the_session_usable() -> None:
    factory = _Factory()
    async with _running_server(_Empty(), session_factory=factory) as port:
        reader, writer = await _connect(port, "alice")
        try:
            connection = factory.connections["alice"]
            with pytest.raises(ValueError, match="wire limit"):
                connection.send(messages.ParameterStatus("key", "a" * 31_000))
            notice = messages.NoticeResponse([(ord("M"), "still connected")])
            connection.send(notice)
            assert await _receive(reader) == notice
        finally:
            writer.close()
            await writer.wait_closed()


async def test_direct_tls_without_an_acceptor_closes_the_connection() -> None:
    async with _running_server(_Empty()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(b"\x16")
            await writer.drain()
            with contextlib.suppress(ConnectionResetError):
                assert await asyncio.wait_for(reader.read(1), timeout=5) == b""
        finally:
            writer.close()
            with contextlib.suppress(ConnectionResetError):
                await writer.wait_closed()


async def test_active_handler_finishes_before_messages_are_pushed() -> None:
    notice = messages.NoticeResponse([(ord("M"), "queued while running")])
    query_started = asyncio.Event()
    finish_query = asyncio.Event()

    class Slow(_Empty):
        async def do_query(self, query: str) -> list[Response]:
            query_started.set()
            await finish_query.wait()
            return await super().do_query(query)

    class Factory(_Factory):
        async def open(self, login: auth.LoginInfo) -> _Empty:
            return Slow()

    factory = Factory()
    async with _running_server(_Empty(), session_factory=factory) as port:
        reader, writer = await _connect(port, "alice")
        try:
            writer.write(messages.Query("SELECT 1").encode())
            await writer.drain()
            await asyncio.wait_for(query_started.wait(), timeout=5)
            factory.connections["alice"].send(notice)
            finish_query.set()
            assert isinstance(await _receive(reader), messages.CommandComplete)
            assert isinstance(await _receive(reader), messages.ReadyForQuery)
            assert await _receive(reader) == notice
        finally:
            finish_query.set()
            writer.close()
            await writer.wait_closed()


async def test_startup_denial_discards_messages_without_sending_ready() -> None:
    notice = messages.NoticeResponse([(ord("M"), "do not send this")])

    class Refusing(_Factory):
        async def open_with_connection(
            self, login: auth.LoginInfo, connection: SessionConnection
        ) -> _Empty:
            connection.send(notice)
            raise errors.UserError(errors.ErrorInfo("ERROR", "28000", "session denied"))

    async with _running_server(_Empty(), session_factory=Refusing()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(messages.Startup(parameters={"user": "alice"}).encode())
            await writer.drain()
            error = await _receive(reader)
            assert isinstance(error, messages.ErrorResponse)
            assert (ord("S"), "FATAL") in error.fields
            assert await asyncio.wait_for(reader.read(1), timeout=5) == b""
        finally:
            writer.close()
            await writer.wait_closed()


async def test_factory_with_only_open_still_works() -> None:
    class LegacyFactory:
        async def open(self, login: auth.LoginInfo) -> _Empty:
            assert login.user == "alice"
            return _Empty()

    factory = cast(server.SessionFactory[_Empty], LegacyFactory())
    async with _running_server(_Empty(), session_factory=factory) as port:
        _, writer = await _connect(port, "alice")
        writer.close()
        await writer.wait_closed()
