"""Encode common Python values for PostgreSQL rows and parameters."""

from __future__ import annotations

import datetime as dt
import math
import struct
from collections.abc import Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, TypeAlias
from uuid import UUID

from pywire.types import Format, Type

if TYPE_CHECKING:
    from pywire.query import FieldInfo

Scalar: TypeAlias = bool | int | float | str | bytes | UUID | dt.date | dt.time | Decimal | None

_INTEGER_BYTES: dict[int, int] = {Type.INT2: 2, Type.INT4: 4, Type.INT8: 8, Type.OID: 4}
_FLOAT_STRUCT: dict[int, str] = {Type.FLOAT4: ">f", Type.FLOAT8: ">d"}
_TEXT_TYPES = {Type.TEXT, Type.VARCHAR, Type.NAME, Type.BPCHAR, Type.JSON, Type.JSONB}
_PG_EPOCH_DATE = dt.date(2000, 1, 1)
_PG_EPOCH_TIMESTAMP = dt.datetime(2000, 1, 1)


def _invalid_value(value: Scalar, expected: str, type_id: int) -> TypeError:
    return TypeError(f"OID {type_id} expected {expected}, got {type(value).__name__}")


def encode_value(value: Scalar, type_id: int, format: int = Format.TEXT) -> bytes | None:
    """Encode a Python scalar as a PostgreSQL field or parameter.

    Supported OIDs cover booleans, integers, OID, floats, UTF-8 strings,
    bytea, JSON and JSONB strings, UUID, date, time, and timestamps.
    Decimal is supported in numeric text format. None encodes SQL NULL.
    Timestamp values must be naive and timestamptz values must have a
    UTC offset. Use explicit encoded cells for other types.
    """
    binary = Format(format) is Format.BINARY
    if value is None:
        return None

    if type_id == Type.BOOL:
        if not isinstance(value, bool):
            raise _invalid_value(value, "bool", type_id)
        return bytes([value]) if binary else b"t" if value else b"f"

    if type_id in _INTEGER_BYTES:
        if isinstance(value, bool) or not isinstance(value, int):
            raise _invalid_value(value, "int", type_id)
        integer = int(value)
        encoded = integer.to_bytes(_INTEGER_BYTES[type_id], "big", signed=type_id != Type.OID)
        return encoded if binary else str(integer).encode()

    if type_id in _FLOAT_STRUCT:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _invalid_value(value, "int or float", type_id)
        number = float(value)
        packed = struct.pack(_FLOAT_STRUCT[type_id], number)
        if binary:
            return packed
        number = struct.unpack(_FLOAT_STRUCT[type_id], packed)[0]
        if math.isnan(number):
            return b"NaN"
        if math.isinf(number):
            return b"Infinity" if number > 0 else b"-Infinity"
        return repr(number).encode()

    if type_id in _TEXT_TYPES:
        if not isinstance(value, str):
            raise _invalid_value(value, "str", type_id)
        if "\0" in value:
            raise ValueError("PostgreSQL strings cannot contain NUL")
        encoded = value.encode("utf-8")
        return b"\x01" + encoded if binary and type_id == Type.JSONB else encoded

    if type_id == Type.BYTEA:
        if not isinstance(value, bytes):
            raise _invalid_value(value, "bytes", type_id)
        return value if binary else b"\\x" + value.hex().encode()

    if type_id == Type.UUID:
        if not isinstance(value, UUID):
            raise _invalid_value(value, "UUID", type_id)
        return value.bytes if binary else str(value).encode()

    if type_id == Type.DATE:
        if not isinstance(value, dt.date) or isinstance(value, dt.datetime):
            raise _invalid_value(value, "date", type_id)
        if binary:
            return (value - _PG_EPOCH_DATE).days.to_bytes(4, "big", signed=True)
        return value.isoformat().encode()

    if type_id == Type.TIME:
        if not isinstance(value, dt.time) or value.utcoffset() is not None:
            raise _invalid_value(value, "time without a UTC offset", type_id)
        if binary:
            seconds = 3600 * value.hour + 60 * value.minute + value.second
            return (seconds * 1_000_000 + value.microsecond).to_bytes(8, "big", signed=True)
        return value.isoformat().encode()

    if type_id in (Type.TIMESTAMP, Type.TIMESTAMPTZ):
        with_zone = type_id == Type.TIMESTAMPTZ
        expected = "datetime with UTC offset" if with_zone else "datetime without UTC offset"
        if not isinstance(value, dt.datetime):
            raise _invalid_value(value, expected, type_id)
        offset = value.utcoffset()
        if (offset is not None) != with_zone:
            raise _invalid_value(value, expected, type_id)
        delta = value.replace(tzinfo=None) - _PG_EPOCH_TIMESTAMP
        if offset is not None:
            delta -= offset
        if binary:
            micros = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
            return micros.to_bytes(8, "big", signed=True)
        return _utc_timestamp_text(delta) if with_zone else value.isoformat(sep=" ").encode()

    if type_id == Type.NUMERIC:
        if not isinstance(value, Decimal):
            raise _invalid_value(value, "Decimal", type_id)
        if binary:
            raise ValueError("Pass explicitly encoded bytes for binary numeric")
        return b"NaN" if value.is_nan() else str(value).encode()

    raise ValueError(f"Unsupported PostgreSQL type OID {type_id}. Supply an encoded cell.")


def _utc_timestamp_text(delta: dt.timedelta) -> bytes:
    try:
        timestamp = _PG_EPOCH_TIMESTAMP + delta
    except OverflowError:
        # A Python offset is less than a day. UTC conversion can reach
        # either adjacent date beyond Python's range, both valid in PostgreSQL.
        time = dt.datetime.min + dt.timedelta(
            seconds=delta.seconds, microseconds=delta.microseconds
        )
        clock = time.time().isoformat()
        if delta.days < 0:
            return f"0001-12-31 {clock}+00:00 BC".encode()
        return f"10000-01-01 {clock}+00:00".encode()
    return f"{timestamp.isoformat(sep=' ')}+00:00".encode()


def encode_row(fields: Sequence[FieldInfo], values: Sequence[Scalar]) -> list[bytes | None]:
    """Encode values using the matching column's OID and result format."""
    if len(values) != len(fields):
        raise ValueError(f"Expected {len(fields)} columns, got {len(values)}")
    return [
        encode_value(value, field.type_id, field.format)
        for field, value in zip(fields, values, strict=True)
    ]


__all__ = ["Scalar", "encode_row", "encode_value"]
