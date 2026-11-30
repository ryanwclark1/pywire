"""Wire fixtures for directional, incremental message decoding."""

import struct
from typing import Literal

import pytest

from pywire import errors, messages


@pytest.mark.parametrize(
    ("phase", "frame", "accepted"),
    [("ssl", b"S", True), ("ssl", b"N", False), ("gss", b"G", True), ("gss", b"N", False)],
)
def test_negotiation_replies_consume_exactly_one_byte(
    phase: Literal["ssl", "gss"], frame: bytes, accepted: bool
) -> None:
    cls = messages.SslResponse if phase == "ssl" else messages.GssEncResponse
    expected = cls(accepted)
    assert expected.accepted is accepted
    assert expected.encode() == frame
    assert cls.decode(frame) == expected
    assert messages.decode_backend(b"", phase=phase) is None
    assert messages.decode_backend(frame + b"next", phase=phase) == (expected, 1)
    with pytest.raises(errors.ProtocolError):
        messages.decode_backend(b"?", phase=phase)


def test_new_backend_codecs_match_wire_fields() -> None:
    copy = messages.CopyBothResponse(1, 2, [1, 0])
    negotiate = messages.NegotiateProtocolVersion(196610, ["_pq_.x"])
    for message, frame in [
        (copy, b"W" + struct.pack("!ibhhh", 11, 1, 2, 1, 0)),
        (negotiate, b"v" + struct.pack("!iii", 19, 196610, 1) + b"_pq_.x\0"),
    ]:
        assert message.encode() == frame
        assert type(message).decode(frame) == message
        assert messages.decode_backend(frame + b"Z") == (message, len(frame))
        for end in range(len(frame)):
            assert messages.decode_backend(frame[:end]) is None
    assert copy.column_formats == [1, 0]
    assert negotiate.newest_minor_protocol == 196610
    assert negotiate.unsupported_options == ["_pq_.x"]


def test_startup_phase_decodes_negotiation_startup_and_cancel() -> None:
    for message, frame in [
        (messages.GssEncRequest(), struct.pack("!ii", 8, 80877104)),
        (messages.SslRequest(), struct.pack("!ii", 8, 80877103)),
        (messages.Startup(3, 9999), struct.pack("!ihh", 9, 3, 9999) + b"\0"),
        (messages.CancelRequest(9, b"ABCD"), struct.pack("!iii", 16, 80877102, 9) + b"ABCD"),
    ]:
        assert message.encode() == frame
        assert type(message).decode(frame) == message
        for end in range(len(frame)):
            assert messages.decode_frontend(frame[:end], phase="startup") is None
        assert messages.decode_frontend(frame + b"next", phase="startup") == (message, len(frame))


@pytest.mark.parametrize(
    ("count", "options"),
    [(1, b"missing terminator"), (2, b"one\0"), (0, b"extra\0"), (-1, b"")],
)
def test_negotiation_rejects_malformed_option_lists(count: int, options: bytes) -> None:
    frame = b"v" + struct.pack("!iii", 12 + len(options), 196610, count) + options
    with pytest.raises(errors.ProtocolError):
        messages.NegotiateProtocolVersion.decode(frame)
    with pytest.raises(errors.ProtocolError):
        messages.decode_backend(frame)


@pytest.mark.parametrize("frame", [b"v" + struct.pack("!ii", 8, 196610), b"v\x7f\xff\xff\xff"])
def test_negotiation_rejects_invalid_frame_lengths(frame: bytes) -> None:
    with pytest.raises(errors.ProtocolError):
        messages.NegotiateProtocolVersion.decode(frame)
    with pytest.raises(errors.ProtocolError):
        messages.decode_backend(frame)


@pytest.mark.parametrize("body", [b"secret\0", b"SCRAM\0\xff\xff\xff\xff", b"\x00\xff", b""])
def test_password_family_preserves_ambiguous_body(body: bytes) -> None:
    frame = b"p" + struct.pack("!i", 4 + len(body)) + body
    expected = messages.PasswordMessageFamily(body)
    assert expected.data == body
    assert expected.encode() == frame
    assert messages.decode_frontend(frame) == (expected, len(frame))
    assert messages.PasswordMessageFamily.decode(frame) == expected


def test_consumed_offsets_can_drain_multiple_frames() -> None:
    first = b"Q\x00\x00\x00\x06x\0"
    rest = b"S\x00\x00\x00\x04Q\x00"
    data = first + rest
    result = messages.decode_frontend(data)
    assert result == (messages.Query("x"), len(first))
    second = messages.decode_frontend(data[result[1] :])
    assert second == (messages.Sync(), 5)
    assert messages.decode_frontend(data[result[1] + second[1] :]) is None
    parameter = messages.ParameterStatus("a", "b")
    assert messages.decode_backend(parameter.encode()) == (parameter, 9)


def test_negotiated_version_controls_key_length() -> None:
    for key in (b"ABCD", b"ABCDEF"):
        cancel = messages.CancelRequest(42, key)
        backend = messages.BackendKeyData(42, key)
        for version in [(3, 0), (3, 2)]:
            if version == (3, 0) and len(key) != 4:
                with pytest.raises(errors.InvalidSecretKey):
                    messages.decode_frontend(
                        cancel.encode(), protocol_version=version, phase="startup"
                    )
                with pytest.raises(errors.InvalidSecretKey):
                    messages.decode_backend(backend.encode(), protocol_version=version)
            else:
                assert messages.decode_frontend(
                    cancel.encode(), protocol_version=version, phase="startup"
                ) == (cancel, 12 + len(key))
                assert messages.decode_backend(backend.encode(), protocol_version=version) == (
                    backend,
                    9 + len(key),
                )


def test_invalid_frames_and_context_are_distinct_from_incomplete_input() -> None:
    with pytest.raises(errors.InvalidMessageType):
        messages.decode_frontend(b"?\0\0\0\x04")
    with pytest.raises(errors.ProtocolError):
        messages.decode_backend(b"W\0\0\0\x04" + b"Z\0\0\0\x05I")
    with pytest.raises(errors.ProtocolError):
        messages.decode_frontend(b"\0\0\0\x04", phase="startup")
    with pytest.raises(errors.ProtocolError):
        messages.decode_frontend(struct.pack("!ii", 9, 80877104) + b"X", phase="startup")
    with pytest.raises(ValueError, match="phase"):
        messages.decode_backend(b"", phase="startup")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="version"):
        messages.decode_frontend(b"", protocol_version=(2, 0))


@pytest.mark.parametrize(
    "message",
    [
        messages.Query("x"),
        messages.Parse("select $1", name="p", type_oids=[23]),
        messages.Bind(portal_name="a", statement_name="p", parameters=[None, b"bytes"]),
        messages.Close("P", "a"),
        messages.Describe("S", "p"),
        messages.Execute("a", 7),
        messages.Sync(),
        messages.Flush(),
        messages.Terminate(),
        messages.CopyData(b"\xff\0"),
        messages.CopyFail("cancel"),
        messages.CopyDone(),
    ],
)
def test_regular_frontend_dispatch(message: messages.FrontendMessage) -> None:
    wire = message.encode()
    assert messages.decode_frontend(wire) == (message, len(wire))


@pytest.mark.parametrize(
    "message",
    [
        messages.Authentication("sasl_continue", data=b"x"),
        messages.ParameterStatus("a", "b"),
        messages.ParseComplete(),
        messages.BindComplete(),
        messages.CloseComplete(),
        messages.PortalSuspended(),
        messages.CommandComplete("SELECT 1"),
        messages.EmptyQueryResponse(),
        messages.ReadyForQuery(messages.TransactionStatus.Transaction),
        messages.ErrorResponse([(ord("M"), "error")]),
        messages.NoticeResponse([(ord("M"), "notice")]),
        messages.NotificationResponse(31, "topic", "payload"),
        messages.ParameterDescription([23, 25]),
        messages.RowDescription([messages.FieldDescription("x", type_id=23, format_code=1)]),
        messages.DataRow(1, b"\0\0\0\x01x"),
        messages.NoData(),
        messages.CopyData(b"\xff\0"),
        messages.CopyFail("cancel"),
        messages.CopyDone(),
        messages.CopyInResponse(1, 2),
        messages.CopyOutResponse(1, 1),
    ],
)
def test_regular_backend_dispatch(message: messages.BackendMessage) -> None:
    wire = message.encode()
    assert messages.decode_backend(wire) == (message, len(wire))


def test_negotiation_and_password_messages_have_value_semantics() -> None:
    for message in (
        messages.GssEncRequest(),
        messages.GssEncResponse(True),
        messages.SslResponse(False),
        messages.CopyBothResponse(1, 2),
        messages.NegotiateProtocolVersion(2),
        messages.PasswordMessageFamily(b"do not print this"),
    ):
        assert hash(type(message).decode(message.encode())) == hash(message)
        assert repr(message).startswith(type(message).__name__ + "(")
        assert "do not print this" not in repr(message)


def test_invalid_negotiation_or_oversized_startup_header() -> None:
    for cls in (messages.SslResponse, messages.GssEncResponse):
        with pytest.raises(errors.InvalidMessageType):
            cls.decode(b"?")
    with pytest.raises(errors.MessageTooLarge):
        messages.decode_frontend(struct.pack("!i", 10001), phase="startup")
    with pytest.raises(ValueError, match="phase"):
        messages.decode_frontend(b"", phase="ssl")  # type: ignore[arg-type]
    with pytest.raises(errors.ProtocolError):
        messages.GssEncRequest.decode(struct.pack("!ii", 9, 80877104) + b"x")
