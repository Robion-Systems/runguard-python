"""HTTP client for RunGuard ingest; graceful when unreachable."""

from __future__ import annotations

import os
import urllib.request
import urllib.error
import json
from typing import Any

_DEFAULT_BASE_URL = "https://api.runguard.io"

_global_api_key: str | None = None
_global_base_url: str | None = None


def init(*, api_key: str, base_url: str | None = None) -> None:
    """Configure the SDK. Call once at app startup."""
    global _global_api_key, _global_base_url
    _global_api_key = api_key
    _global_base_url = base_url or os.environ.get("RUNGUARD_BASE_URL") or _DEFAULT_BASE_URL


def send(payload: dict[str, Any]) -> bool:
    """
    Send an ingest payload to RunGuard.
    Graceful: never raises; returns False if send failed.
    """
    api_key = _global_api_key or os.environ.get("RUNGUARD_API_KEY")
    base_url = _global_base_url or os.environ.get("RUNGUARD_BASE_URL") or _DEFAULT_BASE_URL
    if not api_key:
        return False

    url = base_url.rstrip("/") + "/ingest"
    try:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "x-api-key": api_key,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False
