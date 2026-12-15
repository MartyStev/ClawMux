"""
Strong-reference fire-and-forget tasks.

Plain ``asyncio.create_task(coro)`` without keeping the returned reference is
unsafe: the event loop only holds a weak reference, so the task can be garbage
collected mid-execution, and any exception dies silently.
"""

import asyncio
import random
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from functools import partial
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

# Module-level registry — prevents GC of in-flight background tasks.
_background_tasks: set[asyncio.Task] = set()


def fire_and_forget(coro: Awaitable[Any], *, name: str | None = None) -> asyncio.Task:
    """Schedule *coro* as a background task, log its error on failure."""
    if isinstance(coro, Coroutine):
        task = asyncio.create_task(coro, name=name)
    else:

        async def _wrap() -> Any:
            return await coro

        task = asyncio.create_task(_wrap(), name=name)
    _background_tasks.add(task)

    def _done(t: asyncio.Task) -> None:
        _background_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            logger.error(
                "background_task_error",
                task=name or t.get_name(),
                error=str(exc),
                exc_info=exc,
            )

    task.add_done_callback(_done)
    return task


async def drain_background_tasks(timeout: float) -> None:
    """Wait up to *timeout* seconds for in-flight background tasks, then cancel the rest."""
    deadline = asyncio.get_running_loop().time() + timeout
    while _background_tasks:
        remaining = deadline - asyncio.get_running_loop().time()
        pending = list(_background_tasks)
        if remaining <= 0:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            logger.warning("background_tasks_cancelled_on_shutdown", count=len(pending))
        else:
            await asyncio.wait(pending, timeout=remaining)
        await asyncio.sleep(0)


async def supervise_listener(
    name: str,
    start: Callable[[], Awaitable[None]],
    *,
    base_delay: float = 2.0,
    max_delay: float = 60.0,
) -> None:
    """
    Run an adapter's ``start()`` and retry with capped exponential backoff when it raises.

    A bare ``create_task(adapter.start(...))`` swallows a failed login until shutdown, so the
    channel stays dead while the app reports a healthy start. Returning normally means the
    adapter started (or was stopped); cancellation propagates.
    """
    attempt = 0
    while True:
        try:
            await start()
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            attempt += 1
            delay = min(max_delay, base_delay * 2 ** (attempt - 1))
            delay += random.uniform(0, delay * 0.1)  # noqa: S311 — jitter, not security
            logger.error(
                "adapter_start_failed",
                adapter=name,
                attempt=attempt,
                retry_in_sec=round(delay, 2),
                error=str(e),
                exc_info=e,
            )
            await asyncio.sleep(delay)


def start_supervised_listeners(
    adapters: Iterable[Any],
    on_message: Callable[[Any], Awaitable[None]],
    *,
    base_delay: float = 2.0,
    max_delay: float = 60.0,
) -> list[asyncio.Task]:
    """Start every adapter under supervision; one failing adapter never blocks the others."""
    return [
        asyncio.create_task(
            supervise_listener(
                adapter.name,
                partial(adapter.start, on_message=on_message),
                base_delay=base_delay,
                max_delay=max_delay,
            ),
            name=f"{adapter.name}-listener",
        )
        for adapter in adapters
    ]
