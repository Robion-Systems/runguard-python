"""
Tests for async and threading paths: acapture (asyncio.to_thread-backed) and
capture_sync (real fire-and-forget daemon thread).

These cover the contracts that pre-1.0 silently broke:
- `capture_sync` actually returns immediately, not after the HTTP round-trip.
- `capture()` inside an event loop blocks the loop; `acapture()` doesn't.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

import runguard_sdk as runguard
from runguard_sdk import acapture, capture, capture_sync, init


# ---------------------------------------------------------------------------
# capture_sync — fire-and-forget
# ---------------------------------------------------------------------------


def test_capture_sync_returns_immediately_even_with_slow_server(configured_sdk):
    """The whole point of capture_sync: the caller never blocks on HTTP."""
    configured_sdk.configure(delay_ms=500)
    start = time.monotonic()
    result = capture_sync(ValueError("slow"))
    elapsed = time.monotonic() - start
    assert result is None  # fire-and-forget, no return value
    # Even with a 500ms server, the call returns essentially instantly.
    assert elapsed < 0.05


def test_capture_sync_eventually_sends(configured_sdk):
    """Fire-and-forget doesn't mean lost — the daemon thread does send."""
    configured_sdk.configure(delay_ms=50)
    capture_sync(ValueError("sent eventually"))
    # Poll up to 2s for the request to arrive (server then takes 50ms to respond).
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if configured_sdk.requests():
            break
        time.sleep(0.01)
    assert len(configured_sdk.requests()) == 1
    body = configured_sdk.requests()[0]["body"]
    assert "sent eventually" in body["message"]


def test_capture_sync_never_raises_on_payload_failure():
    """If build_payload itself fails (pathological input), capture_sync swallows."""
    class Broken:
        def __str__(self) -> str:
            raise RuntimeError("no str")

        def __repr__(self) -> str:
            raise RuntimeError("no repr")

        @property
        def __traceback__(self):  # type: ignore[override]
            raise RuntimeError("no tb")

    # Even this monstrosity must not raise.
    capture_sync(Broken())


def test_capture_sync_uses_bounded_executor(configured_sdk):
    """Post-1.0.x: capture_sync goes through a module-level ThreadPoolExecutor
    instead of spawning a fresh Thread per call. Verify the executor exists,
    has the expected name prefix, and is capped at the documented worker
    count (4) so the customer's process can't be DoS-ed by a tight error
    loop spawning unbounded threads."""
    import sys
    capture_module = sys.modules["runguard_sdk.capture"]

    # First call lazily creates the executor.
    capture_sync(ValueError("executor check"))
    executor = capture_module._capture_sync_executor
    assert executor is not None
    # Worker count cap — documented invariant.
    assert executor._max_workers == capture_module._CAPTURE_SYNC_MAX_WORKERS == 4
    # Name prefix matches the documented thread name so ops can spot it in
    # `py-spy dump` or `gdb` output.
    assert executor._thread_name_prefix == "runguard-capture-sync"


def test_capture_sync_spawns_named_worker_threads(configured_sdk):
    """ThreadPoolExecutor in Python 3.9+ doesn't use daemon threads — it
    cleans up via an atexit handler instead. The actually-observable property
    is that workers exist after a capture_sync and they carry the documented
    name prefix so ops can identify them in py-spy / gdb output."""
    capture_sync(ValueError("worker presence check"))
    # Wait briefly for the executor to actually spawn at least one worker.
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if configured_sdk.requests():
            break
        time.sleep(0.01)

    workers = [
        t for t in threading.enumerate()
        if t.name.startswith("runguard-capture-sync")
    ]
    assert workers, "expected at least one runguard-capture-sync worker thread"


def test_capture_sync_handles_executor_shutdown_silently(configured_sdk):
    """If the executor has been shut down (e.g. in tests between cases), a
    subsequent capture_sync must not raise — it should silently drop."""
    import sys
    capture_module = sys.modules["runguard_sdk.capture"]

    capture_sync(ValueError("first"))
    capture_module._shutdown_capture_sync_executor()
    # Submit after shutdown — must not raise. The next call lazily re-creates
    # the executor, so this also tests the re-create path.
    capture_sync(ValueError("after shutdown"))


def test_capture_sync_under_burst_load_does_not_create_unbounded_threads(
    configured_sdk,
):
    """Pre-1.0.x: 1000 capture_sync calls in a tight loop spawned 1000 OS
    threads. Post-fix: thread count stays bounded by max_workers (4)."""
    pre_count = sum(
        1 for t in threading.enumerate() if t.name.startswith("runguard-capture-sync")
    )
    for i in range(200):
        capture_sync(ValueError(f"burst-{i}"))
    # Even before the executor has drained, the live worker thread count is
    # bounded. (Threads pre-existing from prior tests don't matter; we count
    # NEW workers below the cap.)
    post_count = sum(
        1 for t in threading.enumerate() if t.name.startswith("runguard-capture-sync")
    )
    assert post_count <= 4, (
        f"expected <=4 runguard-capture-sync threads, got {post_count} (pre={pre_count})"
    )


# ---------------------------------------------------------------------------
# acapture — asyncio.to_thread-backed
# ---------------------------------------------------------------------------


async def test_acapture_basic_success(configured_sdk):
    result = await acapture(ValueError("async"))
    assert result is True
    assert len(configured_sdk.requests()) == 1


async def test_acapture_returns_false_on_failure(configured_sdk):
    configured_sdk.configure(status=500)
    assert await acapture(ValueError("async")) is False


async def test_acapture_does_not_block_event_loop(configured_sdk):
    """
    The critical property of acapture: while one task waits for the HTTP send,
    other tasks must continue to run. Pre-1.0's `capture()` would block the
    loop for the full HTTP round-trip.
    """
    configured_sdk.configure(delay_ms=300)
    ticks: list[float] = []

    async def heartbeat():
        for _ in range(10):
            await asyncio.sleep(0.02)
            ticks.append(time.monotonic())

    start = time.monotonic()
    hb_task = asyncio.create_task(heartbeat())
    result = await acapture(ValueError("non-blocking"))
    await hb_task
    elapsed = time.monotonic() - start

    assert result is True
    # If acapture blocked the loop, ticks would all happen AFTER the 300ms
    # capture, not during. They should be roughly evenly spaced from t=0.
    assert len(ticks) == 10
    first_tick_relative = ticks[0] - start
    last_tick_relative = ticks[-1] - start
    # First tick within 100ms of start (event loop is alive during capture).
    assert first_tick_relative < 0.1
    # Total span is ~200ms (10 ticks * 20ms); the capture's 300ms shouldn't
    # serialize it.
    assert last_tick_relative < 0.5
    # And the whole thing finishes in roughly the time of capture (300ms),
    # not capture + heartbeats (500ms+).
    assert elapsed < 0.5


async def test_acapture_with_user_metadata(configured_sdk):
    await acapture(ValueError("x"), metadata={"request_id": "abc-123"})
    body = configured_sdk.requests()[0]["body"]
    assert body["metadata"]["request_id"] == "abc-123"


async def test_acapture_with_explicit_service_env_timestamp(configured_sdk):
    await acapture(
        ValueError("x"),
        service="my-async-svc",
        env="canary",
        timestamp="2026-05-18T12:34:56+00:00",
    )
    body = configured_sdk.requests()[0]["body"]
    assert body["service"] == "my-async-svc"
    assert body["env"] == "canary"
    assert body["timestamp"] == "2026-05-18T12:34:56+00:00"


async def test_acapture_inside_running_loop_does_not_deadlock(configured_sdk):
    """Nested async — gather several acaptures concurrently and ensure none
    deadlock against each other or the loop."""
    configured_sdk.configure(delay_ms=50)
    results = await asyncio.gather(
        *(acapture(ValueError(f"#{i}")) for i in range(10))
    )
    assert all(results) is True
    assert len(configured_sdk.requests()) == 10
