"""PostgreSQL scalar, row, and COPY encoders emit the expected wire values."""

from __future__ import annotations

import datetime as dt
import os
import struct
from decimal import Decimal
from typing import Literal
from uuid import UUID

import psycopg
import pytest

from pywire.copy import CopyRowEncoder
from pywire.encoding import Scalar, encode_row, encode_value
from pywire.query import FieldInfo
from pywire.types import Format, Type


@pytest.mark.parametrize(
    ("value", "oid", "text", "binary"),
    [
        (None, Type.INT8, None, None),
        (True, Type.BOOL, b"t", b"\x01"),
        (False, Type.BOOL, b"f", b"\x00"),
        (-42, Type.INT2, b"-42", b"\xff\xd6"),
        (42, Type.INT4, b"42", b"\0\0\0*"),
        (42, Type.INT8, b"42", b"\0" * 7 + b"*"),
        (4_294_967_295, Type.OID, b"4294967295", b"\xff" * 4),
        (Type.INT4, Type.OID, b"23", b"\0\0\0\x17"),
        (1.5, Type.FLOAT4, b"1.5", b"?\xc0\0\0"),
        (1, Type.FLOAT8, b"1.0", b"?\xf0" + b"\0" * 6),
        (float("inf"), Type.FLOAT8, b"Infinity", b"\x7f\xf0" + b"\0" * 6),
        (float("-inf"), Type.FLOAT8, b"-Infinity", b"\xff\xf0" + b"\0" * 6),
        (float("nan"), Type.FLOAT8, b"NaN", struct.pack(">d", float("nan"))),
        ("é", Type.TEXT, "é".encode(), "é".encode()),
        ("", Type.VARCHAR, b"", b""),
        ("a", Type.NAME, b"a", b"a"),
        (" ", Type.BPCHAR, b" ", b" "),
        (b"\x00\xff", Type.BYTEA, b"\\x00ff", b"\x00\xff"),
        ('{"a":1}', Type.JSON, b'{"a":1}', b'{"a":1}'),
        ('{"a":1}', Type.JSONB, b'{"a":1}', b'\x01{"a":1}'),
        (UUID(int=1), Type.UUID, b"00000000-0000-0000-0000-000000000001", b"\0" * 15 + b"\1"),
        (dt.date(2000, 1, 2), Type.DATE, b"2000-01-02", b"\0\0\0\1"),
        (dt.time(0, 0, 0, 10), Type.TIME, b"00:00:00.000010", b"\0" * 7 + b"\n"),
        (
            dt.datetime(1999, 12, 31, 23, 59, 59, 999999),
            Type.TIMESTAMP,
            b"1999-12-31 23:59:59.999999",
            b"\xff" * 8,
        ),
        (
            dt.datetime(2000, 1, 1, 2, tzinfo=dt.timezone(dt.timedelta(hours=2))),
            Type.TIMESTAMPTZ,
            b"2000-01-01 00:00:00+00:00",
            b"\0" * 8,
        ),
    ],
)
def test_encode_scalar(value: Scalar, oid: Type, text: bytes | None, binary: bytes | None) -> None:
    assert encode_value(value, oid) == text
    assert encode_value(value, oid, Format.BINARY) == binary


def test_decimal_text() -> None:
    assert encode_value(Decimal("123.4500"), Type.NUMERIC) == b"123.4500"
    assert encode_value(Decimal("-sNaN"), Type.NUMERIC) == b"NaN"
    with pytest.raises(ValueError, match="binary"):
        encode_value(Decimal("123.4500"), Type.NUMERIC, Format.BINARY)


@pytest.mark.parametrize(
    ("value", "oid"),
    [
        (1, Type.BOOL),
        (True, Type.INT4),
        ("42", Type.INT4),
        (True, Type.FLOAT8),
        (3, Type.TEXT),
        ("x", Type.BYTEA),
        ("x", Type.UUID),
        (dt.datetime(2000, 1, 1), Type.DATE),
        (dt.time(tzinfo=dt.UTC), Type.TIME),
        (dt.datetime(2000, 1, 1), Type.TIMESTAMPTZ),
        (dt.datetime(2000, 1, 1, tzinfo=dt.UTC), Type.TIMESTAMP),
        ("2000-01-01", Type.TIMESTAMP),
        (1, Type.NUMERIC),
    ],
)
def test_reject_mismatched_scalar(value: Scalar, oid: Type) -> None:
    with pytest.raises(TypeError, match="expected"):
        encode_value(value, oid)


def test_invalid_values() -> None:
    with pytest.raises(ValueError, match="OID"):
        encode_value(42, 90_000)
    with pytest.raises(ValueError, match="Format"):
        encode_value(None, Type.TEXT, 2)
    with pytest.raises(OverflowError):
        encode_value(2**15, Type.INT2)
    with pytest.raises(OverflowError):
        encode_value(-1, Type.OID, Format.BINARY)
    with pytest.raises(ValueError, match="NUL"):
        encode_value("a\0b", Type.TEXT)


@pytest.mark.parametrize(
    ("value", "hours", "text"),
    [
        (dt.datetime.min, 1, b"0001-12-31 23:00:00+00:00 BC"),
        (dt.datetime.max, -1, b"10000-01-01 00:59:59.999999+00:00"),
    ],
)
def test_timestamp_offsets_beyond_python_year_boundaries(
    value: dt.datetime, hours: int, text: bytes
) -> None:
    aware = value.replace(tzinfo=dt.timezone(dt.timedelta(hours=hours)))
    assert encode_value(aware, Type.TIMESTAMPTZ) == text
    naive_bytes = encode_value(value, Type.TIMESTAMP, Format.BINARY)
    aware_bytes = encode_value(aware, Type.TIMESTAMPTZ, Format.BINARY)
    assert naive_bytes is not None and aware_bytes is not None
    assert int.from_bytes(aware_bytes, "big", signed=True) == (
        int.from_bytes(naive_bytes, "big", signed=True) - hours * 3_600_000_000
    )


def test_encode_row_applies_field_types_and_formats() -> None:
    fields = [
        FieldInfo("id", type_id=Type.INT4, format=Format.BINARY),
        FieldInfo("active", type_id=Type.BOOL),
        FieldInfo("label"),
    ]
    assert encode_row(fields, (7, False, None)) == [b"\0\0\0\7", b"f", None]
    with pytest.raises(ValueError, match="3 columns"):
        encode_row(fields, (7, False))


def test_copy_text() -> None:
    encoder = CopyRowEncoder([Type.INT4, Type.TEXT, Type.TEXT, Type.TEXT])
    assert encoder.wire_format is Format.TEXT
    assert encoder.header == encoder.trailer == b""
    encoded = encoder.encode([7, None, "\\hello\n\r\t\b\v\f", ""])
    assert encoded == b"7\t\\N\t\\\\hello\\n\\r\\t\\b\\v\\f\t\n"
    with pytest.raises(ValueError, match="4 columns"):
        encoder.encode([7])


def test_copy_csv() -> None:
    encoder = CopyRowEncoder([Type.TEXT] * 7, format="csv")
    assert encoder.wire_format is Format.TEXT
    assert encoder.header == encoder.trailer == b""
    assert encoder.encode([None, "", 'a"b', "a,b", "a\nb", "a\rb", "simple"]) == (
        b',"","a""b","a,b","a\nb","a\rb",simple\n'
    )
    assert CopyRowEncoder([Type.TEXT], format="csv").encode(["\\."]) == b'"\\."\n'


def test_copy_binary() -> None:
    encoder = CopyRowEncoder([Type.INT2, Type.TEXT, Type.TEXT], format="binary")
    assert encoder.wire_format is Format.BINARY
    assert encoder.header == b"PGCOPY\n\xff\r\n\0" + b"\0" * 8
    assert encoder.trailer == b"\xff\xff"
    assert encoder.encode([34, "", None]) == b'\0\3\0\0\0\2\0"\0\0\0\0\xff\xff\xff\xff'
    assert encoder.encode([-1, None, "x"]) == b"\0\3\0\0\0\2\xff\xff\xff\xff\xff\xff\0\0\0\1x"


def test_invalid_copy_configuration() -> None:
    with pytest.raises(ValueError, match="format"):
        CopyRowEncoder([], format="something-else")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="32767"):
        CopyRowEncoder([Type.INT4] * 32768)


@pytest.mark.skipif(
    not os.getenv("PYWIRE_TEST_POSTGRES_DSN"), reason="set PYWIRE_TEST_POSTGRES_DSN"
)
@pytest.mark.parametrize("format", ["text", "csv", "binary"])
@pytest.mark.parametrize("with_rows", [False, True])
def test_postgres_reads_the_encoded_copy_stream(
    format: Literal["text", "csv", "binary"], with_rows: bool
) -> None:
    from psycopg import sql

    encoder = CopyRowEncoder([Type.INT4, Type.TEXT, Type.BYTEA], format=format)
    rows = [(1, "\\.", b"\x00\xff"), (2, "embedded\nnewline", None), (3, "", b""), (4, None, None)]
    if not with_rows:
        rows = []

    with psycopg.connect(os.environ["PYWIRE_TEST_POSTGRES_DSN"]) as connection:
        with connection.cursor() as cursor:
            cursor.execute("CREATE TEMP TABLE encodings (id int, content text, data bytea)")
            statement = sql.SQL("COPY encodings FROM STDIN (FORMAT {})").format(sql.SQL(format))
            with cursor.copy(statement) as copy:
                copy.write(encoder.header)
                for row in rows:
                    copy.write(encoder.encode(row))
                copy.write(encoder.trailer)
            cursor.execute("SELECT id, content, data FROM encodings ORDER BY id")
            assert cursor.fetchall() == rows
