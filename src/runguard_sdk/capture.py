"""Build ingest payload and provide the capture / acapture / capture_sync APIs."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import socket
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Union

from ._version import SDK_NAME, SDK_VERSION

# Module-level warn-once flag for the service fallback. Guarded by a lock so
# concurrent captures in a thread pool (Django/Flask/Celery/gunicorn) don't
# all race to print.
_warned_about_service_fallback = False
_warn_lock = threading.Lock()

# Cached platform string. platform.platform() can be slow on cold start
# (reads /proc on Linux, runs uname on POSIX). Module-level rather than the
# previous function-attribute trick, which was unconventional and surprised
# anyone reading the code.
_cached_platform: Optional[str] = None
_platform_lock = threading.Lock()

# Stack frames whose `filename` matches any of these patterns are considered
# SDK-internal and trimmed from synthesized stacks so the user's call site is
# at the top.
_SDK_PATH_PATTERNS = (
    re.compile(r"[\\/]runguard_sdk[\\/]capture\.py$"),
    re.compile(r"[\\/]runguard_sdk[\\/]client\.py$"),
    re.compile(r"[\\/]runguard_sdk[\\/]__init__\.py$"),
    re.compile(r"[\\/]runguard_sdk[\\/]_version\.py$"),
)

# A Python traceback line looks like:
#   File "/abs/path/foo.py", line 42, in funcname
_TRACEBACK_FRAME_RE = re.compile(r'^\s+File "([^"]+)", line (\d+), in (.+)$')

# Cap on how many user frames a synthesized stack carries. Without a cap,
# capture('plain string raise') inside a deeply nested middleware chain
# transmits hundreds of irrelevant frames.
_MAX_SYNTHESIZED_FRAMES = 50

# Patterns redacted from message / stack / user-metadata string values before
# sending. Mirrors the JS SDK's server-side patterns plus a few additions for
# AWS access keys and generic *_KEY/_TOKEN/_SECRET/_PASSWORD env assignments.
# Customers running secrets-in-traceback scenarios (e.g. exception with a
# bearer token in the source line) are the typical leak path.
_SECRET_PATTERNS = (
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,255}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,255}\b"),
    re.compile(r"\b[A-Za-z0-9._%+-]+:[A-Za-z0-9._%+-]+@"),
    re.compile(
        r"(ANTHROPIC_API_KEY|OPENAI_API_KEY|DATABASE_URL|"
        r"GITHUB_APP_PRIVATE_KEY|GITHUB_APP_CLIENT_SECRET|"
        r"GITHUB_APP_WEBHOOK_SECRET|AWS_SECRET_ACCESS_KEY|"
        r"STRIPE_SECRET_KEY|STRIPE_WEBHOOK_SECRET)\s*=\s*\S+",
        re.IGNORECASE,
    ),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]+=*", re.IGNORECASE),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*(_KEY|_TOKEN|_SECRET|_PASSWORD)\s*=\s*\S+"),
)

# Init-controlled toggles. All atomic single-writes under the GIL; no lock
# needed since they are flag-only and don't form invariant-bearing tuples.
_redact_enabled: bool = True
_collect_hostname: bool = True
_collect_platform: bool = True

# Bounded executor for capture_sync's fire-and-forget HTTP sends. Replaces
# the previous per-call Thread() which could DoS the customer's process via
# unbounded thread creation under an attacker-triggered exception loop.
_capture_sync_executor: Optional[ThreadPoolExecutor] = None
_capture_sync_lock = threading.Lock()
_CAPTURE_SYNC_MAX_WORKERS = 4


def _set_redact_enabled(enabled: bool) -> None:
    """init() forwards its `redact` kwarg here."""
    global _redact_enabled
    _redact_enabled = bool(enabled)


def _set_collect_hostname(enabled: bool) -> None:
    """init() forwards its `collect_hostname` kwarg here."""
    global _collect_hostname
    _collect_hostname = bool(enabled)


def _set_collect_platform(enabled: bool) -> None:
    """init() forwards its `collect_platform` kwarg here."""
    global _collect_platform
    _collect_platform = bool(enabled)


def _shutdown_capture_sync_executor() -> None:
    """
    Tear down the fire-and-forget executor. Called from tests and from the
    at-fork handler in the child (where parent threads no longer exist).

    `cancel_futures=True` (Python 3.9+) drops queued submissions; in-flight
    work is allowed to finish on its own (daemon threads die at process exit).
    """
    global _capture_sync_executor
    with _capture_sync_lock:
        if _capture_sync_executor is not None:
            _capture_sync_executor.shutdown(wait=False, cancel_futures=True)
            _capture_sync_executor = None


def _reset_capture_state_for_testing() -> None:
    """Test-only: reset module-level state so tests don't leak between cases."""
    global _warned_about_service_fallback
    global _cached_platform
    global _redact_enabled, _collect_hostname, _collect_platform
    with _warn_lock:
        _warned_about_service_fallback = False
    with _platform_lock:
        _cached_platform = None
    _redact_enabled = True
    _collect_hostname = True
    _collect_platform = True
    _shutdown_capture_sync_executor()


def _safe_str(value: object) -> str:
    """str() that never raises — falls back to repr() then a placeholder."""
    try:
        return str(value)
    except Exception:
        try:
            return repr(value)
        except Exception:
            try:
                return f"<unstringifiable {type(value).__name__}>"
            except Exception:
                return "<unstringifiable>"


def _redact(text: str) -> str:
    """Apply secret-pattern redaction. Returns the original string unchanged
    if `init(redact=False)` was passed."""
    if not _redact_enabled or not text:
        return text
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


def _is_sdk_path(path: str) -> bool:
    return any(pat.search(path) for pat in _SDK_PATH_PATTERNS)


def _get_message(error: object) -> str:
    if isinstance(error, BaseException):
        text = _safe_str(error)
        return text or type(error).__name__
    return _safe_str(error)


def _augment_traceback(formatted: str) -> str:
    """
    Walk a formatted Python traceback, find the deepest non-SDK frame, and
    prepend a synthetic line in `(file:line:col)` shape that the server-side
    grouping regex (`/\\((.*):(\\d+):(\\d+)\\)/`) will pick up.

    TODO(server): when worker/src/ingest.ts:groupSignature accepts the Python
    `File "path", line N` form natively, this shim can be removed. Until
    then it prevents every Python error with the same message from
    collapsing into one server-side group.
    """
    deepest_user_frame: Optional[tuple[str, int]] = None
    for line in formatted.splitlines():
        m = _TRACEBACK_FRAME_RE.match(line)
        if not m:
            continue
        path, lineno = m.group(1), int(m.group(2))
        if _is_sdk_path(path):
            continue
        deepest_user_frame = (path, lineno)
    if deepest_user_frame is None:
        return formatted
    path, lineno = deepest_user_frame
    # Column 0 — Python only exposes column info in 3.11+ and we don't need
    # precision for grouping. Server signature uses message + path + line only.
    synthetic = f"  at <runguard> ({path}:{lineno}:0)"
    return f"{synthetic}\n{formatted}"


def _synthesize_stack_for_non_exception(value: object) -> str:
    """
    For non-Exception captures we need a stack with at least one
    `(file:line:col)` frame so the server doesn't collapse every such capture
    into one group. Walk the current Python call stack, drop SDK frames,
    cap at _MAX_SYNTHESIZED_FRAMES so payloads stay bounded.
    """
    frames = traceback.extract_stack()
    user_frames = [f for f in frames if not _is_sdk_path(f.filename)]
    # Header line. For an unraised BaseException, prefer type+str; for a
    # non-exception, use the type and stringified value.
    if isinstance(value, BaseException):
        header = f"{type(value).__name__}: {_safe_str(value) or type(value).__name__}"
    else:
        header = f"{type(value).__name__}: {_safe_str(value)}"
    if not user_frames:
        return header
    # Keep only the deepest N frames (the most useful for debugging) plus the
    # immediate top frame for grouping. If the chain is shorter than the cap,
    # all frames pass through.
    if len(user_frames) > _MAX_SYNTHESIZED_FRAMES:
        user_frames = user_frames[-_MAX_SYNTHESIZED_FRAMES:]
    top = user_frames[-1]
    lineno = top.lineno or 0
    # Synthetic line is emitted FIRST so the server's `(file:line:col)` regex
    # finds it without having to scan past the header.
    lines = [f"  at <runguard> ({top.filename}:{lineno}:0)", header]
    # Walk frames deepest-first so the format matches a real Python traceback.
    for frame in reversed(user_frames):
        lines.append(
            f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}'
        )
        if frame.line:
            lines.append(f"    {frame.line}")
    return "\n".join(lines)


def _get_stack(error: object) -> str:
    if isinstance(error, BaseException):
        tb = getattr(error, "__traceback__", None)
        if tb is not None and hasattr(tb, "tb_frame"):
            formatted = "".join(traceback.format_exception(type(error), error, tb))
            return _augment_traceback(formatted)
        # No traceback (un-pickled exception, manually constructed instance).
        # Walk the live Python stack so we still get a unique (file:line:col)
        # frame for server-side grouping.
        return _synthesize_stack_for_non_exception(error)
    return _synthesize_stack_for_non_exception(error)


def _detect_env() -> str:
    """
    Env detection. Order:
      RUNGUARD_ENV → ENVIRONMENT (12-factor convention) → 'production'.
    """
    env = os.environ
    if env.get("RUNGUARD_ENV"):
        return env["RUNGUARD_ENV"]
    if env.get("ENVIRONMENT"):
        return env["ENVIRONMENT"]
    return "production"


def _detect_service() -> str:
    """
    Service detection chain:
      RUNGUARD_SERVICE → OTEL_SERVICE_NAME → K_SERVICE (Cloud Run) →
      FLY_APP_NAME (fly.io) → 'app' (with a one-time stderr warning).
    """
    env = os.environ
    for key in ("RUNGUARD_SERVICE", "OTEL_SERVICE_NAME", "K_SERVICE", "FLY_APP_NAME"):
        value = env.get(key)
        if value:
            return value
    global _warned_about_service_fallback
    with _warn_lock:
        if not _warned_about_service_fallback:
            _warned_about_service_fallback = True
            print(
                '[runguard] service name could not be detected; defaulting to "app". '
                "Pass `service=...` to capture() or set RUNGUARD_SERVICE / "
                "OTEL_SERVICE_NAME.",
                file=sys.stderr,
            )
    return "app"


def _get_cached_platform() -> str:
    global _cached_platform
    with _platform_lock:
        if _cached_platform is None:
            try:
                _cached_platform = platform.platform()
            except Exception:
                _cached_platform = "unknown"
        return _cached_platform


def _collect_auto_metadata() -> dict[str, str]:
    out: dict[str, str] = {
        "sdk_name": SDK_NAME,
        "sdk_version": SDK_VERSION,
        "sdk_runtime": f"python-{platform.python_version()}",
        "sdk_pid": str(os.getpid()),
    }
    if _collect_platform:
        plat = _get_cached_platform()
        if plat:
            out["sdk_platform"] = plat
    if _collect_hostname:
        try:
            host = socket.gethostname()
            if host:
                out["sdk_hostname"] = host
        except Exception:
            # gethostname can raise OSError on misconfigured machines.
            pass
    return out


def _coerce_user_metadata(
    input_meta: Mapping[str, Any],
) -> dict[str, Union[str, int, float, bool]]:
    """
    Coerce user-supplied metadata to JSON-safe primitives.

    - None values are dropped (rather than emitted as JSON null).
    - bool / int / float / str pass through. Boolean is checked first because
      bool is a subclass of int in Python.
    - Nested objects (dict, list, custom classes) are serialized with
      json.dumps(default=str) so the resulting string is parseable JSON —
      matching the JS SDK's behavior, where nested objects survive as JSON.
      Falls back to _safe_str if json.dumps still can't handle it.
    - String values pass through _redact() so the same secret-scrubbing the
      message/stack get applies to metadata too.
    """
    out: dict[str, Union[str, int, float, bool]] = {}
    for key, value in input_meta.items():
        if value is None:
            continue
        if isinstance(value, bool):
            out[key] = value
        elif isinstance(value, (int, float)):
            out[key] = value
        elif isinstance(value, str):
            out[key] = _redact(value)
        else:
            try:
                serialized = json.dumps(value, default=str)
            except Exception:
                serialized = _safe_str(value)
            out[key] = _redact(serialized)
    return out


def _normalize_timestamp(value: Union[str, datetime, None]) -> str:
    if value is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return value


def build_payload(
    error: object,
    *,
    service: Optional[str] = None,
    env: Optional[str] = None,
    timestamp: Union[str, datetime, None] = None,
    metadata: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Build an ingest payload from an error and optional overrides."""
    auto = _collect_auto_metadata()
    user = _coerce_user_metadata(metadata) if metadata else {}
    return {
        "service": service or _detect_service(),
        "env": env or _detect_env(),
        "timestamp": _normalize_timestamp(timestamp),
        "message": _redact(_get_message(error)),
        "stack": _redact(_get_stack(error)),
        # User metadata overrides auto-metadata on conflict, mirroring the JS SDK.
        "metadata": {**auto, **user},
    }


def capture(
    error: object,
    *,
    service: Optional[str] = None,
    env: Optional[str] = None,
    timestamp: Union[str, datetime, None] = None,
    metadata: Optional[Mapping[str, Any]] = None,
) -> bool:
    """
    Build a payload from `error` and send it to RunGuard.

    Returns True if sent (HTTP 2xx), False otherwise. Never raises.

    Synchronous — blocks the caller for up to `timeout` seconds (configured
    at init time; default 3 s). In an asyncio app, prefer `acapture()` to
    avoid blocking the event loop.
    """
    from .client import send as _send

    try:
        payload = build_payload(
            error, service=service, env=env, timestamp=timestamp, metadata=metadata
        )
    except Exception:
        return False
    return _send(payload)


async def acapture(
    error: object,
    *,
    service: Optional[str] = None,
    env: Optional[str] = None,
    timestamp: Union[str, datetime, None] = None,
    metadata: Optional[Mapping[str, Any]] = None,
) -> bool:
    """
    Async-friendly variant of `capture()`. Runs the blocking HTTP send in a
    worker thread via `asyncio.to_thread()` so the event loop is never
    blocked. Requires Python 3.9+.

    Note: `asyncio.to_thread` dispatches to the asyncio default executor,
    which is shared with all other `to_thread` callers in your process. In
    a high-traffic asyncio app where the ingest endpoint stalls at the
    configured timeout, that executor can fill up and block other blocking
    calls (sync DB drivers, file I/O). If that's a concern, document a
    custom executor at the app layer.
    """
    return await asyncio.to_thread(
        capture,
        error,
        service=service,
        env=env,
        timestamp=timestamp,
        metadata=metadata,
    )


def _send_payload_silently(payload: dict[str, Any]) -> None:
    """Worker-side wrapper that swallows everything — fire-and-forget."""
    try:
        from .client import send as _send

        _send(payload)
    except Exception:
        pass


def _ensure_capture_sync_executor() -> Optional[ThreadPoolExecutor]:
    """
    Lazily create the fire-and-forget executor. Returns None if creation
    itself fails (extremely rare; would only happen if Python is so resource-
    starved it can't allocate a thread pool — at which point the SDK silently
    drops captures rather than crashing the user's app).
    """
    global _capture_sync_executor
    with _capture_sync_lock:
        if _capture_sync_executor is None:
            try:
                _capture_sync_executor = ThreadPoolExecutor(
                    max_workers=_CAPTURE_SYNC_MAX_WORKERS,
                    thread_name_prefix="runguard-capture-sync",
                )
            except Exception:
                return None
        return _capture_sync_executor


def capture_sync(
    error: object,
    *,
    service: Optional[str] = None,
    env: Optional[str] = None,
    timestamp: Union[str, datetime, None] = None,
    metadata: Optional[Mapping[str, Any]] = None,
) -> None:
    """
    Fire-and-forget capture. Returns immediately. Never raises.

    The payload is built synchronously (so per-thread context like the
    current call stack is captured correctly), then submitted to a bounded
    `ThreadPoolExecutor` (`max_workers=4`) for the HTTP send. Under sustained
    overload the executor's internal queue grows but the active thread count
    stays bounded — much safer than the pre-1.0.x behavior of spawning a
    fresh OS thread per call.
    """
    try:
        payload = build_payload(
            error, service=service, env=env, timestamp=timestamp, metadata=metadata
        )
    except Exception:
        return
    executor = _ensure_capture_sync_executor()
    if executor is None:
        return
    try:
        executor.submit(_send_payload_silently, payload)
    except RuntimeError:
        # Executor was shut down between _ensure_… and submit (tests).
        return


def _reset_after_fork() -> None:
    """
    Reset module-level locks and the capture_sync executor in the forked
    child. Without this, locks held by a parent thread at the fork moment
    would be inherited locked-forever in the child, and the executor's
    worker threads (which don't exist in the child) would never drain
    submissions.
    """
    global _warn_lock, _platform_lock, _capture_sync_lock
    # Fresh locks — Lock() can't be unlocked from a non-holding thread.
    _warn_lock = threading.Lock()
    _platform_lock = threading.Lock()
    _capture_sync_lock = threading.Lock()
    _shutdown_capture_sync_executor()


# os.register_at_fork was added in 3.7; the SDK requires 3.9+. The handler
# only fires on actual fork() calls (POSIX), not on multiprocessing.spawn or
# threading.
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)
