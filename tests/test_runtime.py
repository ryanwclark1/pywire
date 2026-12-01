"""Tests for the async runtime bridge (`src/runtime.rs`).

These hit the bridge from both directions:

- Rust → Python: `_test_async_sleep` and `_test_async_add` are
  `#[pyfunction]`s that return Python awaitables built from Rust
  futures. Calling them and `await`-ing them from asyncio must yield
  the expected result.
- Python → Rust: `_test_await_python_coro` accepts a Python coroutine,
  drives it from a Rust async context via `pyo3_async_runtimes::tokio::
  into_future`, and returns the awaited value.

These functions are private — they exist for this test file only. As
real async bindings land (auth/query/server), each will exercise the
bridge in its own way.
"""

from __future__ import annotations

import asyncio
import gc
import time
import weakref
from collections.abc import Awaitable, Generator

import pytest

from pywire._pywire import (
    _test_async_add,
    _test_async_sleep,
    _test_await_python_coro,
)
from pywire._query_task import cancellable


async def test_async_sleep_returns_input_value():
    started = time.monotonic()
    result = await _test_async_sleep(0.05)
    elapsed = time.monotonic() - started
    assert result == 0.05
    # Allow generous slack so flaky CI scheduling doesn't flag this.
    assert elapsed >= 0.04


async def test_async_add_returns_sum_across_yields():
    assert await _test_async_add(3, 4) == 7


async def test_python_coro_round_trip():
    async def double(x: int) -> int:
        await asyncio.sleep(0)
        return x * 2

    assert await _test_await_python_coro(double(21)) == 42


async def test_python_coro_propagates_exception():
    async def boom() -> None:
        raise RuntimeError("kaboom")

    with pytest.raises(RuntimeError, match="kaboom"):
        await _test_await_python_coro(boom())


@pytest.mark.parametrize("kind", ["coroutine", "future", "awaitable"])
async def test_query_can_be_cancelled_before_it_starts(kind: str) -> None:
    loop = asyncio.get_running_loop()

    async def should_not_run() -> None:
        pytest.fail("query ran after it was cancelled")

    class CustomAwaitable:
        def __await__(self) -> Generator[object, None, None]:
            return should_not_run().__await__()

    awaitable: Awaitable[None]
    if kind == "coroutine":
        awaitable = should_not_run()
    elif kind == "future":
        awaitable = loop.create_future()
    else:
        awaitable = CustomAwaitable()
    waiter, cancel = cancellable(awaitable, loop)
    cancel()
    await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await waiter
    if isinstance(awaitable, asyncio.Future):
        await asyncio.sleep(0)
        assert awaitable.cancelled()


async def test_cancelled_query_stays_alive_until_async_cleanup_finishes() -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    cleaning_up = asyncio.Event()
    cleanup_future: weakref.ReferenceType[asyncio.Future[None]] | None = None

    async def query_with_cleanup() -> None:
        nonlocal cleanup_future
        started.set()
        try:
            await loop.create_future()
        finally:
            release: asyncio.Future[None] = loop.create_future()
            cleanup_future = weakref.ref(release)
            cleaning_up.set()
            await release

    waiter, cancel = cancellable(query_with_cleanup(), loop)
    task = asyncio.create_task(waiter)
    task_ref = weakref.ref(task)
    await asyncio.wait_for(started.wait(), 2)
    del task, waiter
    cancel()
    del cancel
    await asyncio.wait_for(cleaning_up.wait(), 2)

    gc.collect()
    retained_task = task_ref()
    assert retained_task is not None
    assert cleanup_future is not None
    release = cleanup_future()
    assert release is not None
    release.set_result(None)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(retained_task, 2)


async def test_many_concurrent_sleeps():
    # Verify the runtime really is multi-threaded: ten 50ms sleeps run
    # concurrently should finish well under the serial 500ms total.
    started = time.monotonic()
    results = await asyncio.gather(*[_test_async_sleep(0.05) for _ in range(10)])
    elapsed = time.monotonic() - started
    assert results == [0.05] * 10
    assert elapsed < 0.4
