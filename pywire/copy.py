"""COPY-protocol bindings for pywire.

PostgreSQL's bulk `COPY` runs as a sub-protocol of a query. A handler's
`do_query` starts one by returning a COPY response:

- `COPY ... FROM STDIN` (client → server): return
  `Response.copy_in(handler, columns=...)`. pywire sends `CopyInResponse`,
  then calls `handler.on_copy_data(chunk)` for each `CopyData` message the
  client sends and `handler.on_copy_done()` when it finishes; the row count
  that returns becomes the `COPY n` command tag. If the client aborts,
  `handler.on_copy_fail(message)` runs instead and the client gets an error.
  A `copy_in` must be the last response `do_query` returns.
- `COPY ... TO STDOUT` (server → client): return
  `Response.copy_out(chunks, columns=...)`, where `chunks` is an async
  iterable of `bytes`. Each chunk is sent as one `CopyData` message and
  counts as one row, so yield one row per chunk.

The `CopyHandler` passed to `copy_in` belongs to that one COPY, so keep its
state on `self`:

```python
from pywire.copy import CopyHandler
from pywire.query import Response, SimpleQueryHandler


class Collect(CopyHandler):
    def __init__(self) -> None:
        self.data = bytearray()

    async def on_copy_data(self, chunk: bytes) -> None:
        self.data += chunk

    async def on_copy_done(self) -> int:
        return self.data.count(b"\\n")


class Handler(SimpleQueryHandler):
    async def do_query(self, query: str) -> list[Response]:
        return [Response.copy_in(Collect(), columns=2)]
```

Chunks are opaque: pywire does not parse text, CSV or binary COPY data. A
chunk boundary need not fall on a row boundary for `COPY FROM`.
"""

from __future__ import annotations

import abc
import re
import struct
from collections.abc import Sequence
from typing import Literal

from pywire.encoding import Scalar, encode_value
from pywire.types import Format

_COPY_ESCAPES = {
    b"\\": b"\\\\",
    b"\b": b"\\b",
    b"\f": b"\\f",
    b"\n": b"\\n",
    b"\r": b"\\r",
    b"\t": b"\\t",
    b"\v": b"\\v",
}
_COPY_TEXT_SPECIAL = re.compile(rb"[\\\b\f\n\r\t\v]")
_COPY_CSV_SPECIAL = re.compile(rb'[,"\r\n]')


def _copy_text_field(value: bytes | None) -> bytes:
    if value is None:
        return b"\\N"
    return _COPY_TEXT_SPECIAL.sub(lambda match: _COPY_ESCAPES[match.group()], value)


def _copy_csv_field(value: bytes | None) -> bytes:
    if value is None:
        return b""
    if value in (b"", b"\\.") or _COPY_CSV_SPECIAL.search(value):
        return b'"' + value.replace(b'"', b'""') + b'"'
    return value


class CopyRowEncoder:
    """Encode rows and stream framing for PostgreSQL text, CSV, or binary COPY.

    Text and CSV use PostgreSQL's default delimiters and NULL markers.
    Binary streams contain `header`, zero or more encoded rows, and
    `trailer`. Use `wire_format` for the COPY protocol's format code.
    """

    def __init__(
        self,
        type_ids: Sequence[int],
        *,
        format: Literal["text", "csv", "binary"] = "text",
    ) -> None:
        if format not in ("text", "csv", "binary"):
            raise ValueError(f"Unknown COPY format {format!r}")
        if len(type_ids) > 32767:
            raise ValueError("COPY supports at most 32767 columns")
        self._type_ids = tuple(type_ids)
        self._format = format

    @property
    def wire_format(self) -> Format:
        """The server's COPY format code, 0 for text and CSV or 1 for binary."""
        return Format.BINARY if self._format == "binary" else Format.TEXT

    @property
    def header(self) -> bytes:
        """Bytes to send once before the first data row."""
        return b"PGCOPY\n\xff\r\n\0" + b"\0" * 8 if self._format == "binary" else b""

    @property
    def trailer(self) -> bytes:
        """Bytes to send once after the last data row."""
        return b"\xff\xff" if self._format == "binary" else b""

    def encode(self, values: Sequence[Scalar]) -> bytes:
        """Encode one row, including its binary column count or text line ending."""
        if len(values) != len(self._type_ids):
            raise ValueError(f"Expected {len(self._type_ids)} columns, got {len(values)}")
        cells = [
            encode_value(value, oid, self.wire_format)
            for oid, value in zip(self._type_ids, values, strict=True)
        ]
        if self._format == "binary":
            fields = [
                b"\xff\xff\xff\xff" if cell is None else struct.pack(">i", len(cell)) + cell
                for cell in cells
            ]
            return struct.pack(">h", len(cells)) + b"".join(fields)
        if self._format == "csv":
            return b",".join(map(_copy_csv_field, cells)) + b"\n"
        return b"\t".join(map(_copy_text_field, cells)) + b"\n"


class CopyHandler(abc.ABC):
    """Receives the data of one `COPY ... FROM STDIN`.

    Mirrors pgwire's `CopyHandler` trait: `on_copy_data`, `on_copy_done`
    and `on_copy_fail`. Raising from `on_copy_data` or `on_copy_done`
    aborts the COPY and reports the error to the client (raise a
    `pywire.errors.Error` subclass to choose the SQLSTATE).
    """

    @abc.abstractmethod
    async def on_copy_data(self, chunk: bytes) -> None:
        """Process one `CopyData` payload from the client."""

    @abc.abstractmethod
    async def on_copy_done(self) -> int:
        """The client sent `CopyDone`; return the number of rows copied."""

    async def on_copy_fail(self, message: str) -> None:  # noqa: B027 - default no-op
        """The client sent `CopyFail` with `message`. Default: no-op."""


__all__ = ["CopyHandler", "CopyRowEncoder"]
