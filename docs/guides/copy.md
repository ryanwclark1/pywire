# Bulk data with COPY { #copy }

`COPY ... FROM STDIN` and `COPY ... TO STDOUT` move bulk data in a
sub-protocol of a normal query. Your handler starts one by returning a COPY
response from `do_query`. pgwire runs the message exchange.

## COPY FROM STDIN (client → server)

Return `Response.copy_in(handler, columns=n, format=Format.TEXT)`. pgwire
sends `CopyInResponse` before the client starts sending data.

```mermaid
flowchart TD
    accTitle: COPY FROM STDIN message flow
    accDescr: The server enters copy-in mode. The client sends chunks and then either completes the copy or aborts it.
    request["Client requests COPY FROM STDIN"] --> ready["Server sends CopyInResponse"]
    ready --> transfer["on_copy_data() for each CopyData"]
    transfer -->|CopyDone| done["on_copy_done()<br/>Server sends COPY n"]
    transfer -->|CopyFail| abort["on_copy_fail()<br/>Server sends error 57014"]
```

1. `await handler.on_copy_data(chunk)` runs for each `CopyData` message.
   Chunks are opaque bytes and **need not align with rows**, so buffer them.
2. `await handler.on_copy_done()` runs on `CopyDone`. Return the number of
   rows copied; pywire sends the `COPY n` command tag.
3. If the client aborts, `await handler.on_copy_fail(message)` runs instead,
   and the client gets PostgreSQL's `57014 COPY from stdin failed`, which
   drivers treat as the normal end of an aborted COPY.

The handler object belongs to one COPY on one connection, so per-COPY state
lives on `self`. Raising from `on_copy_data` or `on_copy_done` aborts the COPY
and reports the error.

`copy_in` must be the **last** response in the list that `do_query`
returns. pgwire sends every response in the list without waiting for the
COPY data, so anything after a `copy_in` would reach the client mid-COPY.
pywire answers such a list with SQLSTATE `0A000` instead. `[set_tag,
copy_in]` is fine; `[copy_in, copy_in]` is not.

## COPY TO STDOUT (server → client)

Return `Response.copy_out(chunks, columns=n, format=Format.TEXT)`, where
`chunks` is an async iterable of `bytes`. pgwire skips empty chunks. It sends
one `CopyData` message for each nonempty chunk and counts it as a row in the
`COPY n` tag, so **yield one row per chunk**. The binary trailer has its own
`CopyData` message and is excluded from the row count.

```mermaid
---
config:
    sequence:
        mirrorActors: false
        messageMargin: 24
---
sequenceDiagram
    accTitle: COPY TO STDOUT message flow
    accDescr: The server enters copy-out mode, streams nonempty chunks from the async iterable, and reports the row count. Binary output includes a trailer.
    participant C as Client
    participant S as pywire
    C->>S: COPY TO STDOUT
    S-->>C: CopyOutResponse
    loop Each nonempty chunk
        S-->>C: CopyData
    end
    opt Binary format
        S-->>C: CopyData trailer
    end
    S-->>C: CopyDone
    S-->>C: COPY n
```

## Formats

Use [`CopyRowEncoder`](../api/copy.md) to produce one row per chunk using
PostgreSQL's default text, CSV, or binary format. The encoder handles the
default delimiters, NULL markers, and escaping. Use `encoder.wire_format`
in the COPY response. In binary mode, prepend `encoder.header` to the
first row when using `Response.copy_out`, which appends the trailer. When
writing an entire raw COPY stream, write the header and trailer explicitly,
including for a zero-row binary stream.

```python
from pywire.copy import CopyRowEncoder
from pywire.query import Response
from pywire.types import Type

encoder = CopyRowEncoder([Type.INT4, Type.TEXT], format="csv")

async def chunks():
    yield encoder.encode([17, "labeled, correctly"])

response = Response.copy_out(chunks(), columns=2, format=encoder.wire_format)
```

pywire does not parse COPY data. For `format=Format.TEXT` (also used by CSV),
rows are lines in PostgreSQL's text or CSV COPY format. For
`format=Format.BINARY`:

- on COPY FROM, the client's chunks carry the `PGCOPY` header, the tuples and
  the trailer;
- on COPY TO, put the 19-byte header in your **first** chunk, together with
  the first row. pgwire appends the trailer.

!!! warning "Errors inside `copy_out`"
    If the chunk iterator raises, pgwire sends the client a `CopyFail` and
    then the error. That's upstream pgwire behavior; libpq-based clients
    report it as a protocol error rather than the original SQLSTATE.
    Validate the export before you return `copy_out` where you can.

## How COPY BOTH works

PostgreSQL uses COPY BOTH for replication. After sending
`CopyBothResponse`, the server and client can each send `CopyData`.
Sending `CopyDone` ends that sender's stream. The peer can keep sending
until it finishes its own stream. An error aborts both directions.
[PostgreSQL protocol flow](https://www.postgresql.org/docs/18/protocol-flow.html#PROTOCOL-COPY)

```mermaid
flowchart TD
    accTitle: COPY BOTH message flow
    accDescr: The client and server can send data concurrently. After either sends CopyDone the other side can continue until it also sends CopyDone.
    duplex["CopyBothResponse<br/>Client and server can send CopyData"]
    duplex -->|"Client sends CopyDone"| out["Only the server can send CopyData"]
    duplex -->|"Server sends CopyDone"| in["Only the client can send CopyData"]
    out -->|"Server sends CopyDone"| done["Return to command processing"]
    in -->|"Client sends CopyDone"| done
```

`pywire.messages` can encode and decode `CopyBothResponse` and the data
frames. Live COPY BOTH in the server awaits a pgwire release that reads
and writes concurrently. See the [feature matrix](../feature-matrix.md).

## Runnable example

```python
--8<-- "examples/copy_data.py"
```

See the [`pywire.copy` API reference](../api/copy.md) for the callback signatures.
