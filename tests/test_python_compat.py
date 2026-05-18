"""
Python-version-compatibility tests.

The SDK declares `requires-python = ">=3.9"`. This file verifies behavior
that varies across 3.9 / 3.10 / 3.11 / 3.12 / 3.13:

- ExceptionGroup (3.11+) — added by PEP 654 for asyncio TaskGroup and
  user-raised groups.
- Walrus operator / structural pattern matching (3.10+) — not a runtime
  concern for the SDK itself, but verifies our codebase parses everywhere.
- Notes on exceptions (3.11+, via add_note) — these should appear in the
  formatted stack.
- `__traceback__` shape (stable across versions).
- `asyncio.to_thread` (added in 3.9).
- PEP 678 exception groups in an asyncio TaskGroup (3.11+).

When a feature is unavailable on the current interpreter, the test is
skipped rather than failing.
"""

from __future__ import annotations

import asyncio
import sys

import pytest

import runguard_sdk as runguard
from runguard_sdk import acapture, build_payload, capture


# ---------------------------------------------------------------------------
# Walrus + match (3.10+) — sanity that the SDK files parse on the minimum
# requires-python (3.9). We don't actually USE walrus / match in the SDK
# source for 3.9 compatibility; this test would catch regressions.
# ---------------------------------------------------------------------------


def test_sdk_imports_clean_on_current_python():
    """A regression in syntax-level compatibility would fail here at import."""
    import importlib

    importlib.reload(runguard)


# ---------------------------------------------------------------------------
# 3.11+ — Exception.add_note and ExceptionGroup
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.version_info < (3, 11), reason="add_note requires 3.11+")
def test_exception_with_add_note_includes_note_in_stack():
    """PEP 678: notes attached to an exception should survive into the
    formatted traceback so they're useful in the dashboard."""

    def will_raise() -> None:
        try:
            raise ValueError("base error")
        except ValueError as exc:
            exc.add_note("hint: check the upstream config")
            raise

    try:
        will_raise()
    except ValueError as err:
        payload = build_payload(err)

    assert "base error" in payload["stack"]
    assert "hint: check the upstream config" in payload["stack"]


@pytest.mark.skipif(sys.version_info < (3, 11), reason="ExceptionGroup requires 3.11+")
def test_exception_group_captured_with_all_inner_messages():
    """An ExceptionGroup contains multiple sub-exceptions. The formatted
    traceback should mention each."""
    # Defined inline because exception group syntax (`except*`) is a syntax
    # error pre-3.11; using the class directly is portable.
    inner_errors: list[BaseException] = [
        ValueError("inner-A"),
        RuntimeError("inner-B"),
    ]
    group = sys.modules["builtins"].ExceptionGroup("group failure", inner_errors)  # type: ignore[attr-defined]

    try:
        raise group
    except BaseException as err:  # noqa: BLE001
        payload = build_payload(err)

    assert "group failure" in payload["stack"]
    assert "inner-A" in payload["stack"]
    assert "inner-B" in payload["stack"]


@pytest.mark.skipif(sys.version_info < (3, 11), reason="TaskGroup requires 3.11+")
async def test_asyncio_taskgroup_propagated_exception_group(configured_sdk):
    """TaskGroup raises an ExceptionGroup when multiple tasks fail. The SDK
    must serialize that without losing inner detail."""
    captured: list[BaseException] = []

    async def fail_with(msg: str) -> None:
        raise RuntimeError(msg)

    try:
        async with asyncio.TaskGroup() as tg:  # type: ignore[attr-defined]
            tg.create_task(fail_with("first"))
            tg.create_task(fail_with("second"))
    except BaseException as err:  # noqa: BLE001
        captured.append(err)
        await acapture(err)

    assert captured  # TaskGroup did raise.
    sent = configured_sdk.requests()[0]["body"]
    assert "first" in sent["stack"]
    assert "second" in sent["stack"]


# ---------------------------------------------------------------------------
# 3.11+ — Column-precise tracebacks
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.version_info < (3, 11), reason="Column info requires 3.11+")
def test_column_precise_traceback_does_not_break_our_regex():
    """3.11 added column markers (`^^^^`) to tracebacks. Our `File "..."` regex
    must still match the lines we care about."""

    def deepest() -> None:
        raise RuntimeError("col-precise")

    try:
        deepest()
    except RuntimeError as err:
        payload = build_payload(err)

    # First line is still our synthetic `at <runguard>` frame.
    assert payload["stack"].splitlines()[0].startswith("  at <runguard>")
    # And the column markers (if present) don't trip the augmenter.
    assert "RuntimeError: col-precise" in payload["stack"]


# ---------------------------------------------------------------------------
# 3.9 minimum — asyncio.to_thread must exist
# ---------------------------------------------------------------------------


def test_asyncio_to_thread_available():
    """The SDK's acapture() depends on asyncio.to_thread (added 3.9)."""
    assert hasattr(asyncio, "to_thread")


async def test_acapture_actually_runs_on_thread_pool(configured_sdk):
    """Confirm acapture dispatches to the default executor, not the loop thread."""
    import threading

    loop_thread = threading.get_ident()
    main_thread_inside_send: list[int] = []

    # Monkeypatch send to record the thread it ran on.
    original_send = runguard.client.send

    def recording_send(payload):
        main_thread_inside_send.append(threading.get_ident())
        return original_send(payload)

    runguard.client.send = recording_send  # type: ignore[assignment]
    try:
        await acapture(ValueError("x"))
    finally:
        runguard.client.send = original_send  # type: ignore[assignment]
    assert main_thread_inside_send
    # send() ran on a worker thread, not the asyncio loop's thread.
    assert main_thread_inside_send[0] != loop_thread


# ---------------------------------------------------------------------------
# 3.12 — PEP 692 typed kwargs, etc. (no SDK code path, just import sanity)
# ---------------------------------------------------------------------------


def test_module_version_accessible_for_telemetry():
    """Customers should be able to introspect the SDK version at runtime."""
    assert runguard.__version__
    assert runguard.SDK_VERSION == runguard.__version__


# ---------------------------------------------------------------------------
# Wide-input safety — these used to crash older error trackers
# ---------------------------------------------------------------------------


def test_unicode_surrogate_in_message_does_not_crash():
    """Lone surrogates can sneak in via Windows API responses and crash
    json.dumps unless we're careful."""
    bad = "broken surrogate: \udc80"
    payload = build_payload(ValueError(bad))
    # Just need: no exception and the message contains the input or a
    # substitution.
    assert isinstance(payload["message"], str)


def test_message_with_control_characters_survives():
    payload = build_payload(ValueError("ctrl chars: \x00\x01\x07\x1f"))
    assert "ctrl chars" in payload["message"]


def test_recursive_exception_chain_does_not_recurse_forever():
    """Some libraries (notably `tenacity` retry wrappers) build very deep
    exception chains via `raise from`. Verify we format without stack-overflow."""

    def make_chain(depth: int) -> Exception:
        outer = Exception("top")
        cur = outer
        for i in range(depth):
            new = Exception(f"link-{i}")
            cur.__cause__ = new
            cur = new
        return outer

    err = make_chain(500)
    payload = build_payload(err)
    assert "top" in payload["stack"]
