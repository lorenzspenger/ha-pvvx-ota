"""Deterministic waits for tests: no fixed delay stands in for "the other task has got that far"."""

import asyncio
import time
from collections.abc import Callable


async def settle(cycles: int = 25) -> None:
    """Let every task that can run without a timer or an outside event run until it blocks (a fixed number of event-loop
    turns, not a wall-clock wait). What is blocked on a lock, an event or a gate is still blocked afterwards."""
    for _ in range(cycles):
        await asyncio.sleep(0)


async def wait_until(condition: Callable[[], object], timeout: float = 10.0) -> None:
    """Return as soon as ``condition()`` holds: the loop is given a turn between checks, so timers and tasks the condition
    depends on keep running. ``timeout`` only bounds a hang (the failure message is the condition, not a stall)."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"condition not reached within {timeout:.0f} s")
        await asyncio.sleep(0)
