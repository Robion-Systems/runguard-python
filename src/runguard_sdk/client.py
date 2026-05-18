"""HTTP client for RunGuard ingest. Graceful — never raises."""

from __future__ import annotations

import json
import os
import platform
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

from ._version import SDK_NAME, SDK_VERSION

_DEFAULT_BASE_URL = "https://api.runguard.ai"
_DEFAULT_TIMEOUT_SECONDS = 3.0

# Module-level config — protected by _config_lock so concurrent init() calls
# (e.g. during gunicorn fork+exec, or Celery worker boot) don't tear the state.
_config_lock = threading.Lock()
_global_api_key: Optional[str] = None
_global_base_url: Optional[str] = None
_global_timeout: Optional[float] = None
_global_allow_insecure_http: bool = False

# Cached User-Agent. python_version() doesn't change at runtime; cache the
# whole string to skip the call on every send.
_cached_user_agent: Optional[str] = None

# Warn-once flag for the insecure-base-url path (parallel to the service
# fallback warn in capture.py).
_warned_about_insecure_http = False
_insecure_warn_lock = threading.Lock()


def _reset_client_state_for_testing() -> None:
    """Test-only: reset module-level config so tests don't leak between cases."""
    global _global_api_key, _global_base_url, _global_timeout
    global _global_allow_insecure_http, _warned_about_insecure_http
    global _cached_user_agent
    with _config_lock:
        _global_api_key = None
        _global_base_url = None
        _global_timeout = None
        _global_allow_insecure_http = False
    with _insecure_warn_lock:
        _warned_about_insecure_http = False
    _cached_user_agent = None


def _parse_timeout_env() -> Optional[float]:
    raw = os.environ.get("RUNGUARD_TIMEOUT_MS")
    if not raw:
        return None
    try:
        ms = float(raw)
    except ValueError:
        return None
    if ms <= 0:
        return None
    return ms / 1000.0


def _maybe_warn_insecure_http(url: str) -> None:
    """Emit one stderr warning per process if base_url is HTTP and the
    customer didn't pass `allow_insecure_http=True`."""
    global _warned_about_insecure_http
    with _insecure_warn_lock:
        if _warned_about_insecure_http:
            return
        _warned_about_insecure_http = True
    print(
        f'[runguard] base_url "{url}" uses insecure http:// scheme. The api_key '
        "and full error payload (including tracebacks) will be sent in "
        "cleartext. Set allow_insecure_http=True to silence this warning, "
        "or use https://.",
        file=sys.stderr,
    )


def init(
    *,
    api_key: str,
    base_url: Optional[str] = None,
    timeout: Optional[float] = None,
    allow_insecure_http: bool = False,
    redact: bool = True,
    collect_hostname: bool = True,
    collect_platform: bool = True,
) -> None:
    """
    Configure the SDK. Safe to call multiple times; the last call wins.

    Args:
      api_key:               Required. An empty string is allowed and treated as
                             "not configured" — capture() short-circuits and
                             returns False without making a network call.
      base_url:              Defaults to RUNGUARD_BASE_URL env, then
                             https://api.runguard.ai.
      timeout:               HTTP send timeout in seconds. Defaults to
                             RUNGUARD_TIMEOUT_MS env (ms), then 3 s. Floor 0.001s.
      allow_insecure_http:   If False (default), a one-time stderr warning is
                             printed when base_url uses http://. The send still
                             happens, but you must opt in to silence the warning.
      redact:                If True (default), apply built-in secret patterns
                             to message / stack / metadata before sending.
                             Set False only if you've audited your captures.
      collect_hostname:      If True (default), attach socket.gethostname() as
                             sdk_hostname metadata. Set False for k8s/cluster
                             deployments where pod names leak topology.
      collect_platform:      If True (default), attach platform.platform() as
                             sdk_platform metadata. Set False to avoid OS
                             fingerprint disclosure.
    """
    global _global_api_key, _global_base_url, _global_timeout
    global _global_allow_insecure_http, _cached_user_agent
    resolved_base = base_url or os.environ.get("RUNGUARD_BASE_URL") or _DEFAULT_BASE_URL
    if timeout is None:
        resolved_timeout = _parse_timeout_env() or _DEFAULT_TIMEOUT_SECONDS
    else:
        resolved_timeout = max(float(timeout), 0.001)
    with _config_lock:
        _global_api_key = api_key
        _global_base_url = resolved_base
        _global_timeout = resolved_timeout
        _global_allow_insecure_http = bool(allow_insecure_http)
    # Forward the capture-layer toggles. Imported locally to avoid a
    # module-load-time cycle. The submodule is named explicitly because
    # `from . import capture` would resolve to the `capture` function
    # re-exported in __init__.py, not the submodule.
    from .capture import (
        _set_collect_hostname,
        _set_collect_platform,
        _set_redact_enabled,
    )
    _set_redact_enabled(redact)
    _set_collect_hostname(collect_hostname)
    _set_collect_platform(collect_platform)
    # Invalidate UA cache in case test code changes versions between inits.
    _cached_user_agent = None


def _resolved_config() -> Optional[tuple[str, str, float, bool]]:
    """Return (api_key, base_url, timeout, allow_insecure_http) or None when
    not configured."""
    with _config_lock:
        api_key = _global_api_key
        base_url = _global_base_url
        timeout = _global_timeout
        allow_insecure = _global_allow_insecure_http
    if not api_key:
        # init() not called (or called with empty key) — fall back to env.
        # Empty-string api_key from init() must NOT pick up env (explicit
        # empty-string call is "intentionally unconfigured").
        if api_key is None:
            api_key = os.environ.get("RUNGUARD_API_KEY")
        if not api_key:
            return None
    if not base_url:
        base_url = os.environ.get("RUNGUARD_BASE_URL") or _DEFAULT_BASE_URL
    if not timeout:
        timeout = _parse_timeout_env() or _DEFAULT_TIMEOUT_SECONDS
    return api_key, base_url, timeout, allow_insecure


def _user_agent() -> str:
    """Build the SDK User-Agent string. Cached after first call.

    The default Python-urllib UA is blocked at the Cloudflare edge with HTTP
    403 / error 1010 — this header is load-bearing on every CF-fronted
    RunGuard deploy.
    """
    global _cached_user_agent
    if _cached_user_agent is None:
        _cached_user_agent = (
            f"{SDK_NAME}/{SDK_VERSION} python/{platform.python_version()}"
        )
    return _cached_user_agent


def send(payload: dict[str, Any]) -> bool:
    """
    Send an ingest payload to RunGuard.

    Returns True on HTTP 2xx, False on anything else (missing key, network
    error, non-2xx response, timeout, SSL error, DNS failure, …). Never raises.
    """
    cfg = _resolved_config()
    if cfg is None:
        return False
    api_key, base_url, timeout, allow_insecure = cfg

    # Scheme allowlist. urllib.request handlers also dispatch on file://,
    # ftp://, etc. — refuse anything that isn't HTTP(S) at all so a malicious
    # env injection can't trick the SDK into hitting a custom URL opener or
    # a non-HTTP endpoint. The check runs BEFORE the http-warn so misconfigs
    # like base_url="file:///etc/passwd" surface as a silent drop rather than
    # an attempt.
    try:
        parsed = urllib.parse.urlparse(base_url)
    except Exception:
        return False
    scheme = parsed.scheme.lower()
    if scheme == "http":
        if not allow_insecure:
            _maybe_warn_insecure_http(base_url)
    elif scheme != "https":
        # Unknown / unsupported scheme. Silent drop — capture() never raises.
        return False

    try:
        body = json.dumps(payload).encode("utf-8")
    except (TypeError, ValueError):
        # Payload contains something json can't serialize. Coercion happens
        # upstream in build_payload, so this is a belt-and-braces guard.
        return False

    url = base_url.rstrip("/") + "/ingest"
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "User-Agent": _user_agent(),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError:
        # 4xx/5xx — server reachable, told us no.
        return False
    except Exception:
        # Network/SSL/DNS/timeout — graceful-failure contract says never raise.
        return False


def _reset_client_after_fork() -> None:
    """
    Reset client-side locks in the forked child. Parent threads don't exist
    here; any lock state inherited from the parent could only deadlock.
    """
    global _config_lock, _insecure_warn_lock
    _config_lock = threading.Lock()
    _insecure_warn_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_client_after_fork)
