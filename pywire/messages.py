"""Owned PostgreSQL wire messages and incremental, directional message decoders.

Use a message's `encode()` and `Class.decode(data)` when its type is known.
Use `decode_frontend` or `decode_backend` to parse the next typed message from
a byte stream. Untagged startup packets and single-byte transport replies
require the appropriate connection phase.
"""

from typing import Literal, TypeAlias

from pywire._pywire.messages import (
    Authentication,
    BackendKeyData,
    Bind,
    BindComplete,
    CancelRequest,
    Close,
    CloseComplete,
    CommandComplete,
    CopyBothResponse,
    CopyData,
    CopyDone,
    CopyFail,
    CopyInResponse,
    CopyOutResponse,
    DataRow,
    Describe,
    EmptyQueryResponse,
    ErrorResponse,
    Execute,
    FieldDescription,
    Flush,
    GssEncRequest,
    GssEncResponse,
    NegotiateProtocolVersion,
    NoData,
    NoticeResponse,
    NotificationResponse,
    ParameterDescription,
    ParameterStatus,
    Parse,
    ParseComplete,
    PasswordMessage,
    PasswordMessageFamily,
    PortalSuspended,
    Query,
    ReadyForQuery,
    RowDescription,
    SASLInitialResponse,
    SASLResponse,
    SslRequest,
    SslResponse,
    Startup,
    Sync,
    Terminate,
    TransactionStatus,
    decode_backend,
    decode_frontend,
)

AuthenticationKind: TypeAlias = Literal[
    "ok",
    "cleartext_password",
    "kerberos_v5",
    "md5_password",
    "sasl",
    "sasl_continue",
    "sasl_final",
]
"""Values of `Authentication.kind`."""

FrontendMessage: TypeAlias = (
    Startup
    | SslRequest
    | GssEncRequest
    | CancelRequest
    | PasswordMessageFamily
    | Query
    | Parse
    | Close
    | Bind
    | Describe
    | Execute
    | Flush
    | Sync
    | Terminate
    | CopyData
    | CopyFail
    | CopyDone
)

BackendMessage: TypeAlias = (
    SslResponse
    | GssEncResponse
    | Authentication
    | ParameterStatus
    | BackendKeyData
    | NegotiateProtocolVersion
    | ParseComplete
    | CloseComplete
    | BindComplete
    | PortalSuspended
    | CommandComplete
    | EmptyQueryResponse
    | ReadyForQuery
    | ErrorResponse
    | NoticeResponse
    | NotificationResponse
    | ParameterDescription
    | RowDescription
    | DataRow
    | NoData
    | CopyData
    | CopyFail
    | CopyDone
    | CopyInResponse
    | CopyOutResponse
    | CopyBothResponse
)

__all__ = [
    "FrontendMessage",
    "BackendMessage",
    "CopyBothResponse",
    "GssEncRequest",
    "GssEncResponse",
    "NegotiateProtocolVersion",
    "PasswordMessageFamily",
    "SslResponse",
    "decode_backend",
    "decode_frontend",
    "AuthenticationKind",
    "Authentication",
    "BackendKeyData",
    "Bind",
    "BindComplete",
    "CancelRequest",
    "Close",
    "CloseComplete",
    "CommandComplete",
    "CopyData",
    "CopyDone",
    "CopyFail",
    "CopyInResponse",
    "CopyOutResponse",
    "DataRow",
    "Describe",
    "EmptyQueryResponse",
    "ErrorResponse",
    "Execute",
    "FieldDescription",
    "Flush",
    "NoData",
    "NoticeResponse",
    "NotificationResponse",
    "ParameterDescription",
    "ParameterStatus",
    "Parse",
    "ParseComplete",
    "PasswordMessage",
    "PortalSuspended",
    "Query",
    "ReadyForQuery",
    "RowDescription",
    "SASLInitialResponse",
    "SASLResponse",
    "SslRequest",
    "Startup",
    "Sync",
    "Terminate",
    "TransactionStatus",
]
