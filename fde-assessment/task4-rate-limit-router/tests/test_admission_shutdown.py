"""Shutdown paths of the group-commit queue.

Four branches in :mod:`admission` carried ``# pragma: no cover - shutdown``.
They are all reachable, and they are the branches that decide whether a
restarting worker drops admissions on the floor: a caller whose future is never
resolved hangs until its own timeout, and a caller whose future resolves to a
stale result is charged for work that never happened.

Shutdown is exactly where a queue is least likely to be exercised by accident
and most likely to be wrong, so "it only runs during shutdown" is a reason to
test it rather than a reason not to.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from admission import _GroupCommitQueue


def identity_batch(payloads):
    """Return each payload unchanged, standing in for a real batch apply."""
    return list(payloads)


async def test_a_cancelled_worker_waiting_on_the_queue_exits_cleanly():
    """Cancelling an idle worker returns rather than raising out of the task."""
    queue = _GroupCommitQueue(identity_batch, name="test")
    first = await queue.submit("a")
    assert first == "a"

    # The worker is now parked on queue.get() with nothing to do.
    await queue.aclose()
    assert queue._worker is None


async def test_closing_an_idle_queue_twice_is_safe():
    """A second shutdown must not raise on an already-stopped worker."""
    queue = _GroupCommitQueue(identity_batch, name="test")
    await queue.submit("a")
    await queue.aclose()
    await queue.aclose()


async def test_a_cancelled_batch_fails_its_group_rather_than_hanging_it():
    """Cancellation mid-apply resolves every future in the group.

    Without this the callers wait forever: their futures were never resolved,
    and the task that would have resolved them is gone.
    """
    release = threading.Event()
    entered = threading.Event()

    def blocking_batch(payloads):
        """Park in the worker thread until the test releases it."""
        entered.set()
        release.wait(timeout=5)
        return list(payloads)

    queue = _GroupCommitQueue(blocking_batch, name="test")
    pending = asyncio.create_task(queue.submit("a"))

    # Wait until the batch is genuinely executing in its thread.
    await asyncio.to_thread(entered.wait, 5)

    closing = asyncio.create_task(queue.aclose())
    await asyncio.sleep(0.05)
    release.set()
    await closing

    with pytest.raises(RuntimeError, match="admission queue closed"):
        await pending


async def test_items_left_in_the_queue_are_failed_on_close():
    """Anything queued but never picked up is resolved, not abandoned."""
    release = threading.Event()
    entered = threading.Event()

    def blocking_batch(payloads):
        """Hold the worker so later submissions pile up behind it."""
        entered.set()
        release.wait(timeout=5)
        return list(payloads)

    queue = _GroupCommitQueue(blocking_batch, name="test", max_batch=1)
    held = asyncio.create_task(queue.submit("held"))
    await asyncio.to_thread(entered.wait, 5)

    # These sit in the queue: the worker is busy and max_batch is 1.
    queued = [asyncio.create_task(queue.submit(f"q{i}")) for i in range(3)]
    await asyncio.sleep(0.05)

    closing = asyncio.create_task(queue.aclose())
    await asyncio.sleep(0.05)
    release.set()
    await closing

    for task in queued:
        with pytest.raises(RuntimeError, match="admission queue closed"):
            await task
    held.cancel()


async def test_submitting_after_close_is_refused_immediately():
    """A closed queue says so rather than accepting work nothing will drain."""
    queue = _GroupCommitQueue(identity_batch, name="test")
    await queue.submit("a")
    await queue.aclose()

    with pytest.raises(RuntimeError, match="closed"):
        await queue.submit("b")


async def test_a_batch_failure_does_not_stop_the_worker():
    """One bad group fails its own callers and the queue keeps serving.

    This is the neighbouring branch to the cancellation path and the reason the
    two are distinguished: a routine exception must not look like a shutdown.
    """
    calls = {"n": 0}

    def flaky_batch(payloads):
        """Fail the first group, then behave."""
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("boom")
        return list(payloads)

    queue = _GroupCommitQueue(flaky_batch, name="test")
    try:
        with pytest.raises(ValueError, match="boom"):
            await queue.submit("first")

        assert await queue.submit("second") == "second"
    finally:
        await queue.aclose()
