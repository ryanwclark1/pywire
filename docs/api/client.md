# Client

`pywire.client.connect` opens an authenticated PostgreSQL session on Linux and macOS. The [PostgreSQL client guide](../guides/client.md) shows how to configure verified TLS and execute queries.

```python
from pywire.client import connect

async with await connect(dsn) as conn:
    result, = await conn.simple_query("SELECT 42")
    assert result.rows == [(b"42",)]
```

## Connection operations

| Operation | Result |
| --- | --- |
| `await connect(dsn, cafile=...)` | A `Connection` using pgwire's DSN syntax and the selected TLS trust roots |
| `await conn.simple_query(sql)` | A list of `QueryResult` objects, each with a command tag, field descriptions and rows |
| `await conn.prepare(sql, name=..., parameter_types=...)` | A `Description` with parameter type OIDs and output columns |
| `await conn.bind(statement, parameters, portal=..., parameter_formats=..., result_formats=...)` | A bound portal on the server |
| `await conn.describe(target, name)` | A statement or portal `Description` |
| `await conn.execute(portal, max_rows=...)` | An `Execution` with rows, a command tag and a suspension flag |
| `await conn.close_target(target, name)` | Closes a statement or portal |
| `await conn.send(message)` and `await conn.receive()` | Send one frontend message or receive one backend message |
| `await conn.cancel()` | Request cancellation of the active query on a separate socket |
| `await conn.close()` | Terminate the connection |

A row is a tuple of owned `bytes` or `None` for SQL NULL. Result field descriptions use the types in [pywire.messages](messages.md). When PostgreSQL reports an error, `DatabaseError.info` carries the structured [ErrorInfo](errors.md), including its SQLSTATE.

## Reference

::: pywire.client
    options:
      show_source: false
      heading_level: 3
      members_order: source
