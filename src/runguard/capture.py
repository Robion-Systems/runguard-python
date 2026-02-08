"""Build ingest payload from an error; stack capture and env auto-detect."""

from __future__ import annotations

import os
import traceback
from datetime import datetime, timezone
from typing import Any

# Avoid circular import: import client only when sending
def _send(payload: dict[str, Any]) -> bool:
    from .client import send as _send_impl
    return _send_impl(payload)


def _get_message(error: BaseException | Any) -> str:
    if isinstance(error, BaseException):
        return str(error) or type(error).__name__
    return str(error)


def _get_stack(error: BaseException | Any) -> str:
    if isinstance(error, BaseException):
        tb = getattr(error, "__traceback__", None)
        # __traceback__ can be a list in some environments (e.g. exceptiongroup)
        if tb is not None and hasattr(tb, "tb_frame"):
            return "".join(traceback.format_exception(type(error), error, tb))
        return "".join(traceback.format_exception(type(error), error, None))
    return str(error)


def _detect_env() -> str:
    return os.environ.get("RUNGUARD_ENV") or os.environ.get("ENV") or "production"


def _detect_service() -> str:
    return os.environ.get("RUNGUARD_SERVICE") or "app"


def build_payload(
    error: BaseException | Any,
    *,
    service: str | None = None,
    env: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build an ingest payload from an error and optional overrides."""
    return {
        "service": service or _detect_service(),
        "env": env or _detect_env(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "message": _get_message(error),
        "stack": _get_stack(error),
        **({"metadata": metadata} if metadata else {}),
    }


def capture(
    error: BaseException | Any,
    *,
    service: str | None = None,
    env: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> bool:
    """Build payload from error and send to RunGuard. Returns True if sent, False otherwise."""
    payload = build_payload(error, service=service, env=env, metadata=metadata)
    return _send(payload)


def capture_sync(
    error: BaseException | Any,
    *,
    service: str | None = None,
    env: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Fire-and-forget: build and send, never raises."""
    try:
        capture(error, service=service, env=env, metadata=metadata)
    except Exception:
        pass
