"""Keep a query's asyncio task alive and cancel it from the Rust callback."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, TypeVar

_T = TypeVar("_T")
_cancelling_tasks: set[asyncio.Task[Any]] = set()


def cancellable(
    awaitable: Awaitable[_T], loop: asyncio.AbstractEventLoop
) -> tuple[Coroutine[Any, Any, _T], Callable[[], None]]:
    task: asyncio.Task[Any] | None = None
    cancelled = False

    async def wait() -> _T:
        nonlocal task
        if cancelled:
            if isinstance(awaitable, Coroutine):
                awaitable.close()
            elif isinstance(awaitable, asyncio.Future):
                awaitable.get_loop().call_soon_threadsafe(awaitable.cancel)
            raise asyncio.CancelledError
        task = asyncio.current_task()
        try:
            return await awaitable
        finally:
            task = None

    def cancel_on_loop() -> None:
        nonlocal cancelled
        cancelled = True
        if task is not None:
            # Rust has dropped its waiter. Keep asynchronous cleanup alive.
            _cancelling_tasks.add(task)
            task.add_done_callback(_cancelling_tasks.discard)
            task.cancel()

    def cancel() -> None:
        loop.call_soon_threadsafe(cancel_on_loop)

    return wait(), cancel
