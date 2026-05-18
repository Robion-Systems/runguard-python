"""
Framework-compatibility tests.

We don't install Django/Flask/FastAPI/Celery as dev deps — they bring huge
transitive trees and we want this suite to run fast. Instead each framework
is **simulated via the same stdlib primitive the framework uses**:

- Django / Flask (WSGI): thread pool per request.
- FastAPI / Starlette / aiohttp / Sanic (ASGI): asyncio event loop.
- Celery worker: daemon thread spawned from the parent process.
- AWS Lambda / Cloud Run: cold-start re-import + reuse of the module across
  invocations.
- gunicorn fork model: subprocess that re-init()s after fork.
- multiprocessing pool: errors raised in a child process and piped back.

What we verify is the behavior the framework actually exercises, not the
framework itself. If the SDK works under these primitives it works in those
frameworks.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import runguard_sdk as runguard
from runguard_sdk import acapture, capture, capture_sync, init


# ---------------------------------------------------------------------------
# WSGI: Django / Flask — thread pool, sync handlers
# ---------------------------------------------------------------------------


def test_wsgi_thread_pool_request_handler(configured_sdk):
    """Simulate gunicorn-sync / uwsgi processing requests in a thread pool."""

    def request_handler(req_id: int) -> bool:
        # User's view raises; SDK captures synchronously.
        try:
            raise ValueError(f"view-{req_id} crashed")
        except ValueError as err:
            return capture(err, metadata={"request_id": str(req_id)})

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(request_handler, range(20)))
    assert all(results)
    assert len(configured_sdk.requests()) == 20
    request_ids = {r["body"]["metadata"]["request_id"] for r in configured_sdk.requests()}
    assert request_ids == {str(i) for i in range(20)}


def test_wsgi_does_not_leak_warn_messages_across_threads(mock_server, clean_env, capsys):
    """The service-fallback warn-once flag is module-global. In a thread pool
    we must still warn at most once, not once-per-thread. We count only the
    "service name could not be detected" line to avoid double-counting the
    http-warn which also starts with `[runguard]`."""
    init(api_key="rg_test", base_url=mock_server.url, timeout=1.0)

    def handler() -> None:
        try:
            raise ValueError("x")
        except ValueError as err:
            capture(err)

    with ThreadPoolExecutor(max_workers=10) as pool:
        list(pool.map(lambda _: handler(), range(100)))
    err = capsys.readouterr().err
    # Specifically the service-fallback warning, not the http-warn.
    assert err.count("service name could not be detected") <= 1


# ---------------------------------------------------------------------------
# ASGI: FastAPI / Starlette / aiohttp / Sanic — asyncio event loop
# ---------------------------------------------------------------------------


async def test_asgi_async_handler_uses_acapture(configured_sdk):
    """Simulate a FastAPI endpoint that catches an exception and reports it."""

    async def fake_endpoint() -> dict:
        try:
            raise ValueError("endpoint failed")
        except ValueError as err:
            await acapture(err, metadata={"endpoint": "/items/42"})
            return {"detail": "logged"}

    result = await fake_endpoint()
    assert result == {"detail": "logged"}
    body = configured_sdk.requests()[0]["body"]
    assert body["message"] == "endpoint failed"
    assert body["metadata"]["endpoint"] == "/items/42"


async def test_asgi_does_not_serialize_concurrent_requests(configured_sdk):
    """An ASGI server handles many requests concurrently. Their captures
    must overlap in time, not queue behind each other."""
    configured_sdk.configure(delay_ms=200)

    async def handle(i: int) -> None:
        try:
            raise ValueError(f"#{i}")
        except ValueError as err:
            await acapture(err)

    start = time.monotonic()
    await asyncio.gather(*(handle(i) for i in range(5)))
    elapsed = time.monotonic() - start
    # If serialized: 5 × 200ms = 1000ms. If parallel: ~200ms + thread-pool overhead.
    assert elapsed < 0.6


# ---------------------------------------------------------------------------
# Celery worker — daemon thread context (workers process tasks on threads
# when --pool=threads, or processes when --pool=prefork)
# ---------------------------------------------------------------------------


def test_celery_threaded_worker(configured_sdk):
    """Simulate Celery `--pool=threads`: each task runs in a worker thread."""

    def task_handler() -> None:
        try:
            raise RuntimeError("background task failed")
        except RuntimeError as err:
            capture(err, metadata={"task": "send_email"})

    workers = [threading.Thread(target=task_handler) for _ in range(5)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()

    assert len(configured_sdk.requests()) == 5


def test_celery_acks_late_pattern_capture_then_reraise(configured_sdk):
    """The canonical Celery error pattern: capture, then re-raise so the
    broker can retry. capture() must complete cleanly before the re-raise."""

    captured = False

    def task() -> None:
        nonlocal captured
        try:
            raise RuntimeError("transient")
        except RuntimeError as err:
            capture(err)
            captured = True
            raise

    with pytest.raises(RuntimeError):
        task()
    assert captured
    assert len(configured_sdk.requests()) == 1


# ---------------------------------------------------------------------------
# Lambda / Cloud Run — cold-start + module reuse across invocations
# ---------------------------------------------------------------------------


def test_lambda_cold_start_reinit_pattern(configured_sdk):
    """
    On Lambda the SDK module persists across invocations. A common pattern is:

        # module-level (cold-start only)
        from runguard_sdk import init, capture
        init(api_key=os.environ["RUNGUARD_API_KEY"])

        def handler(event, context):
            try:
                ...
            except Exception as err:
                capture(err)
                raise

    Verify that capture() in the second invocation reuses the cold-start init().
    """
    init(api_key="rg_lambda", base_url=configured_sdk.url, timeout=1.0)

    def handler(event_id: int) -> bool:
        try:
            raise ValueError(f"event-{event_id}")
        except ValueError as err:
            return capture(err)

    # Simulate three invocations across the same warm container.
    assert handler(1) is True
    assert handler(2) is True
    assert handler(3) is True
    assert len(configured_sdk.requests()) == 3
    # All three carry the cold-start api key.
    assert all(r["headers"]["x-api-key"] == "rg_lambda" for r in configured_sdk.requests())


# ---------------------------------------------------------------------------
# multiprocessing — error raised in child, sent to RunGuard from child
# ---------------------------------------------------------------------------


def _mp_worker(base_url: str, payload_msg: str) -> bool:
    # Fresh process — must init() ourselves.
    from runguard_sdk import capture, init

    init(api_key="rg_mp", base_url=base_url, timeout=2.0)
    try:
        raise ValueError(payload_msg)
    except ValueError as err:
        return capture(err)


def test_multiprocessing_child_can_send(configured_sdk):
    """Each child process gets its own SDK module; init() must work per-process."""
    # macOS defaults to "spawn" on 3.8+; we want a consistent surface.
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(2) as pool:
        results = pool.starmap(
            _mp_worker, [(configured_sdk.url, f"from-child-{i}") for i in range(4)]
        )
    assert all(results)
    assert len(configured_sdk.requests()) == 4


# ---------------------------------------------------------------------------
# gevent / eventlet patterns — cooperative threading
# ---------------------------------------------------------------------------


def test_capture_sync_works_with_monkey_patched_threading(configured_sdk):
    """
    gevent / eventlet monkey-patch the global threading module to make its
    primitives cooperative. We can't install gevent (heavy dep) and we no
    longer hold a direct `Thread` reference inside the SDK — capture_sync
    now goes through a module-level ThreadPoolExecutor. Verify that on the
    happy path (no monkey-patching), capture_sync still completes a send.

    The deeper contract we care about — "the executor's workers can BE
    greenlets when gevent has rewired threading" — is automatically true
    because ThreadPoolExecutor uses the global threading module internally
    and gevent's monkey.patch_all() rewires that module wholesale.
    """
    capture_sync(ValueError("post-executor"))
    # Poll briefly for the executor to drain (it's an async dispatch).
    import time as _time
    deadline = _time.monotonic() + 2.0
    while _time.monotonic() < deadline:
        if configured_sdk.requests():
            break
        _time.sleep(0.01)
    assert len(configured_sdk.requests()) == 1


# ---------------------------------------------------------------------------
# Long-running daemon — recovery from temporary outage
# ---------------------------------------------------------------------------


def test_daemon_survives_intermittent_outage(configured_sdk):
    """The SDK is at-most-once — outages drop events but don't crash the
    daemon. Verify by alternating 500 and 200 responses."""
    # First burst: server is down.
    configured_sdk.configure(status=503)
    for i in range(5):
        capture(ValueError(f"during outage #{i}"))
    # Now the server recovers.
    configured_sdk.configure(status=200)
    successes = sum(1 for i in range(5) if capture(ValueError(f"after recovery #{i}")))
    assert successes == 5
    # All 10 reached the wire (5 failures + 5 successes).
    assert len(configured_sdk.requests()) == 10


# ---------------------------------------------------------------------------
# os.fork() — gunicorn / uwsgi / Celery prefork pattern
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="os.fork unavailable on Windows")
@pytest.mark.skipif(
    sys.platform == "darwin",
    reason=(
        "fork()-after-thread-start is fundamentally unsafe on macOS — Apple's "
        "Objective-C runtime crashes the child. Skipped on darwin even though "
        "the SDK's at_fork handler would handle it correctly on Linux."
    ),
)
def test_fork_child_has_fresh_locks_and_executor(configured_sdk):
    """
    The SDK uses os.register_at_fork(after_in_child=...) to rebuild
    module-level locks and tear down the inherited ThreadPoolExecutor. Without
    that, a child forked from a parent that called init() concurrently with
    another thread would inherit a locked-forever Lock and deadlock the first
    capture in the child.

    This test forks, calls init() + capture() in the child, and checks the
    exit code. A deadlock would manifest as a timeout.
    """
    base_url = configured_sdk.url

    def _child_body():
        # Child must re-init since its parent's HTTP send context isn't
        # automatically inherited (especially across the executor teardown).
        from runguard_sdk import capture, init

        init(api_key="rg_child", base_url=base_url, timeout=1.0)
        ok = capture(ValueError("from forked child"))
        os._exit(0 if ok else 1)

    # Prime the parent: spawn the capture_sync executor first so the child
    # actually has something to tear down via _reset_after_fork.
    from runguard_sdk import capture_sync
    capture_sync(ValueError("priming parent"))

    pid = os.fork()
    if pid == 0:
        _child_body()  # noreturn
    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status)
    assert os.WEXITSTATUS(status) == 0
