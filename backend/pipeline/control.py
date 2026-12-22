"""Control signals shared by the graph and task worker."""

import asyncio


class LeaseLost(Exception):
    """Execution no longer owns a durable task."""


async def gather_and_drain(coroutines):
    """Keep child tasks owned until all have exited, including on cancellation."""
    tasks = [asyncio.create_task(coro) for coro in coroutines]
    joined = asyncio.gather(*tasks)
    try:
        return await asyncio.shield(joined)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        draining = asyncio.gather(*tasks, return_exceptions=True)
        while not draining.done():
            try:
                await asyncio.shield(draining)
            except asyncio.CancelledError:
                # A second cancellation must not detach a child in cleanup.
                continue
        if joined.done() and not joined.cancelled():
            joined.exception()
        raise
