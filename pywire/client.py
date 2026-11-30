"""Async PostgreSQL wire client backed by the Rust pgwire client runtime."""

from __future__ import annotations

import asyncio
import ssl
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from os import PathLike
from types import TracebackType
from typing import TYPE_CHECKING, Literal, Self, TypeAlias

from pywire import errors, messages

if TYPE_CHECKING:
    from pywire._pywire.client import Transport

Row: TypeAlias = tuple[bytes | None, ...]
"""A row of owned values in each column's PostgreSQL wire format."""

# Only regular tagged frontend messages can be sent on an established connection.
FrontendMessage: TypeAlias = (
    messages.Query
    | messages.Parse
    | messages.Bind
    | messages.Describe
    | messages.Execute
    | messages.Close
    | messages.Flush
    | messages.Sync
    | messages.Terminate
    | messages.CopyData
    | messages.CopyDone
    | messages.CopyFail
    | messages.PasswordMessageFamily
)


class DatabaseError(errors.Error):
    """An ErrorResponse from PostgreSQL, including SQLSTATE and diagnostics."""

    def __init__(self, info: errors.ErrorInfo) -> None:
        self.info = info
        super().__init__(f"{info.code}: {info.message}")


@dataclass(frozen=True)
class QueryResult:
    """One simple-query result. An empty statement has a None tag."""

    tag: str | None
    fields: list[messages.FieldDescription]
    rows: list[Row]


@dataclass(frozen=True)
class Description:
    """Wire parameter OIDs and result columns for a statement or portal."""

    parameter_types: list[int]
    fields: list[messages.FieldDescription]


@dataclass(frozen=True)
class Execution:
    """One portal execution. A suspended portal may be executed again."""

    tag: str | None
    rows: list[Row]
    suspended: bool


def _portal(target: Literal["statement", "portal"]) -> bool:
    if target not in ("statement", "portal"):
        raise ValueError("target must be 'statement' or 'portal'")
    return target == "portal"


class Connection:
    """An authenticated connection. Operations on its query socket are serialized."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    @property
    def protocol_version(self) -> tuple[int, int]:
        """The protocol version selected at startup."""
        return self._transport.protocol_version

    @property
    def server_parameters(self) -> dict[str, str]:
        """A snapshot of the most recently received server parameters."""
        return self._transport.server_parameters

    @property
    def transaction_status(self) -> messages.TransactionStatus:
        """Status from the most recently consumed ReadyForQuery."""
        return self._transport.transaction_status

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def simple_query(self, sql: str) -> list[QueryResult]:
        """Run a simple query and collect each statement's results."""
        results = await self._transport.simple_query(sql)
        return [QueryResult(tag, fields, list(map(tuple, rows))) for tag, fields, rows in results]

    async def prepare(
        self, sql: str, *, name: str | None = None, parameter_types: Sequence[int] = ()
    ) -> Description:
        """Parse and describe a statement. OID zero requests server inference."""
        return Description(*await self._transport.prepare(sql, name, parameter_types))

    async def bind(
        self,
        statement: str | None = None,
        parameters: Sequence[bytes | None] = (),
        *,
        portal: str | None = None,
        parameter_formats: Sequence[int] = (),
        result_formats: Sequence[int] = (),
    ) -> None:
        """Bind encoded parameters to a portal. Format codes are 0 (text) or 1 (binary)."""
        await self._transport.bind(statement, parameters, portal, parameter_formats, result_formats)

    async def describe(
        self, target: Literal["statement", "portal"], name: str | None = None
    ) -> Description:
        """Describe a prepared statement or a bound portal."""
        return Description(*await self._transport.describe(_portal(target), name))

    async def execute(self, portal: str | None = None, *, max_rows: int = 0) -> Execution:
        """Execute a bound portal. Zero requests all remaining rows."""
        tag, rows, suspended = await self._transport.execute(portal, max_rows)
        return Execution(tag, list(map(tuple, rows)), suspended)

    async def close_target(
        self, target: Literal["statement", "portal"], name: str | None = None
    ) -> None:
        """Close a prepared statement or portal and synchronize the connection."""
        await self._transport.close_target(_portal(target), name)

    async def cancel(self) -> None:
        """Send a PostgreSQL CancelRequest on a separate connection."""
        await self._transport.cancel()

    async def send(self, message: FrontendMessage) -> None:
        """Send and flush one regular frontend message."""
        await self._transport.send(message.encode())

    async def receive(self) -> messages.BackendMessage:
        """Receive one owned backend message on the query socket."""
        return await self._transport.receive()

    def drain_notifications(self) -> tuple[list[messages.NotificationResponse], int]:
        """Return buffered query notifications and the count dropped since the previous drain."""
        return self._transport.drain_notifications()

    async def close(self) -> None:
        """Terminate and close this connection. May be called more than once."""
        await self._transport.close()


def _trust_roots(cafile: str | PathLike[str] | None) -> list[bytes]:
    return ssl.create_default_context(cafile=cafile).get_ca_certs(binary_form=True)


async def connect(dsn: str, *, cafile: str | PathLike[str] | None = None) -> Connection:
    """Authenticate using a pgwire DSN and TLS mode. cafile selects trusted PEM CAs."""
    if sys.platform == "win32":
        raise NotImplementedError("pgwire 0.42.3's client transport requires Unix")
    from pywire._pywire.client import connect as native_connect

    roots = await asyncio.to_thread(_trust_roots, cafile)
    return Connection(await native_connect(dsn, roots))


__all__ = [
    "Connection",
    "DatabaseError",
    "Description",
    "Execution",
    "FrontendMessage",
    "QueryResult",
    "Row",
    "connect",
]
