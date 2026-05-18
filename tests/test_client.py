"""
Tests for runguard.client: HTTP send, header construction, init configuration,
graceful failure under every transport failure mode.

These tests use the in-process mock HTTP server fixture from conftest.py so
they hit the actual urllib.request code path rather than mocking it.
"""

from __future__ import annotations

import threading
import time

import pytest

import runguard_sdk as runguard
from runguard_sdk import (
    SDK_NAME,
    SDK_VERSION,
    _reset_client_state_for_testing,
    capture,
    init,
    send,
)


# ---------------------------------------------------------------------------
# HTTP success path
# ---------------------------------------------------------------------------


def test_send_2xx_returns_true(configured_sdk):
    err = ValueError("test")
    assert capture(err) is True
    reqs = configured_sdk.requests()
    assert len(reqs) == 1
    assert reqs[0]["method"] == "POST"
    assert reqs[0]["path"] == "/ingest"


def test_send_includes_api_key_header(configured_sdk):
    capture(ValueError("x"))
    req = configured_sdk.requests()[0]
    assert req["headers"]["x-api-key"] == "rg_test"


def test_send_includes_custom_user_agent(configured_sdk):
    """The default Python-urllib UA is blocked by Cloudflare's WAF — every
    request must carry a recognizable RunGuard UA."""
    capture(ValueError("x"))
    ua = configured_sdk.requests()[0]["headers"]["user-agent"]
    assert ua.startswith(f"{SDK_NAME}/{SDK_VERSION} python/")
    # Defensively check Python version segment is present.
    assert "python/" in ua


def test_send_includes_content_type(configured_sdk):
    capture(ValueError("x"))
    assert configured_sdk.requests()[0]["headers"]["content-type"] == "application/json"


def test_send_body_is_valid_json_with_required_fields(configured_sdk):
    capture(ValueError("test"))
    body = configured_sdk.requests()[0]["body"]
    assert isinstance(body, dict)
    for key in ("service", "env", "timestamp", "message", "stack", "metadata"):
        assert key in body


# ---------------------------------------------------------------------------
# HTTP failure paths — never throw, always return False
# ---------------------------------------------------------------------------


def test_send_401_returns_false(configured_sdk):
    configured_sdk.configure(status=401, body=b'{"error":"unauthorized"}')
    assert capture(ValueError("x")) is False


def test_send_500_returns_false(configured_sdk):
    configured_sdk.configure(status=500, body=b'{"error":"oops"}')
    assert capture(ValueError("x")) is False


def test_send_unreachable_host_returns_false(clean_env):
    init(api_key="rg_test", base_url="http://127.0.0.1:1", timeout=0.5)
    assert capture(ValueError("x")) is False


def test_send_hangs_times_out_returns_false(mock_server, clean_env):
    mock_server.configure(hang=True)
    init(api_key="rg_test", base_url=mock_server.url, timeout=0.2)
    start = time.monotonic()
    result = capture(ValueError("x"))
    elapsed = time.monotonic() - start
    assert result is False
    # Should abort at ~timeout, well before the server's 60s hang.
    assert elapsed < 2.0


def test_send_dns_failure_returns_false(clean_env):
    init(
        api_key="rg_test",
        base_url="http://this-host-deliberately-does-not-exist.runguard.invalid",
        timeout=2.0,
    )
    assert capture(ValueError("x")) is False


# ---------------------------------------------------------------------------
# Configuration / init
# ---------------------------------------------------------------------------


def test_empty_api_key_short_circuits_no_network_call(mock_server, clean_env):
    """Empty key must not waste a fetch slot — would have produced a guaranteed 401."""
    init(api_key="", base_url=mock_server.url)
    assert capture(ValueError("x")) is False
    assert mock_server.requests() == []


def test_never_initialized_with_no_env_var_short_circuits(mock_server, clean_env):
    """init() not called and RUNGUARD_API_KEY unset → silent False."""
    assert capture(ValueError("x")) is False
    assert mock_server.requests() == []


def test_api_key_from_env_var_used_when_not_inited(monkeypatch, mock_server, clean_env):
    monkeypatch.setenv("RUNGUARD_API_KEY", "rg_from_env")
    monkeypatch.setenv("RUNGUARD_BASE_URL", mock_server.url)
    assert capture(ValueError("x")) is True
    assert mock_server.requests()[0]["headers"]["x-api-key"] == "rg_from_env"


def test_init_replaces_previous_config(mock_server, clean_env):
    init(api_key="rg_first", base_url="http://127.0.0.1:1")
    init(api_key="rg_second", base_url=mock_server.url)
    capture(ValueError("x"))
    assert mock_server.requests()[0]["headers"]["x-api-key"] == "rg_second"


def test_init_minimum_timeout_clamp(mock_server, clean_env):
    """Zero or negative timeouts collapse to a tiny positive value rather than
    raising — capture() must never throw."""
    init(api_key="rg_test", base_url=mock_server.url, timeout=0)
    # Just verify it doesn't raise; sends might succeed since localhost is fast.
    capture(ValueError("x"))  # must not raise


def test_init_timeout_from_env_ms(monkeypatch, mock_server, clean_env):
    monkeypatch.setenv("RUNGUARD_TIMEOUT_MS", "100")
    mock_server.configure(delay_ms=400)
    init(api_key="rg_test", base_url=mock_server.url)  # no timeout arg → env
    start = time.monotonic()
    result = capture(ValueError("x"))
    elapsed = time.monotonic() - start
    assert result is False
    assert elapsed < 0.35  # < 350ms; ample slack for CI


def test_init_timeout_env_invalid_falls_back_to_default(monkeypatch, mock_server, clean_env):
    monkeypatch.setenv("RUNGUARD_TIMEOUT_MS", "not-a-number")
    init(api_key="rg_test", base_url=mock_server.url)
    assert capture(ValueError("x")) is True


def test_init_timeout_env_negative_ignored(monkeypatch, mock_server, clean_env):
    monkeypatch.setenv("RUNGUARD_TIMEOUT_MS", "-100")
    init(api_key="rg_test", base_url=mock_server.url)
    # Negative env value is ignored; default applies; success.
    assert capture(ValueError("x")) is True


def test_init_explicit_timeout_overrides_env(monkeypatch, mock_server, clean_env):
    monkeypatch.setenv("RUNGUARD_TIMEOUT_MS", "10000")
    mock_server.configure(delay_ms=400)
    init(api_key="rg_test", base_url=mock_server.url, timeout=0.1)
    start = time.monotonic()
    result = capture(ValueError("x"))
    elapsed = time.monotonic() - start
    assert result is False
    # Explicit init(timeout=0.1) overrides the env's 10s.
    assert elapsed < 0.35


def test_base_url_with_trailing_slash_is_normalized(mock_server, clean_env):
    init(api_key="rg_test", base_url=mock_server.url + "/")
    capture(ValueError("x"))
    assert mock_server.requests()[0]["path"] == "/ingest"


# ---------------------------------------------------------------------------
# Thread safety
# ---------------------------------------------------------------------------


def test_concurrent_inits_do_not_tear_state(configured_sdk):
    """gunicorn fork-and-init, Django settings autoreload, etc. can race init()
    against in-flight captures. The lock guarantees no torn state."""
    errors: list[BaseException] = []

    def race_init():
        try:
            for _ in range(50):
                init(api_key="rg_test", base_url=configured_sdk.url, timeout=1.0)
        except Exception as exc:
            errors.append(exc)

    def race_capture():
        try:
            for _ in range(50):
                capture(ValueError("concurrent"))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=race_init) for _ in range(3)] + [
        threading.Thread(target=race_capture) for _ in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [], errors


def test_concurrent_captures_all_arrive(configured_sdk):
    """Stress test: 50 captures across 5 threads. All must arrive without
    swallowed exceptions or lost requests."""
    def fire():
        for _ in range(10):
            capture(ValueError("concurrent"))

    threads = [threading.Thread(target=fire) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(configured_sdk.requests()) == 50


# ---------------------------------------------------------------------------
# Post-review hardening: HTTPS enforcement, scheme allowlist, SSL errors, UA cache
# ---------------------------------------------------------------------------


def test_http_base_url_warns_once_on_first_send(mock_server, clean_env, capsys):
    """Customers who set base_url=http://... by accident get a one-time
    stderr warning. The send still proceeds — this matches the JS SDK and
    other industry SDKs (no surprise breakage in local-dev workflows)."""
    init(api_key="rg_test", base_url=mock_server.url, timeout=1.0)
    # mock_server.url is "http://127.0.0.1:NNNN" — insecure.
    capture(ValueError("first"))
    out = capsys.readouterr()
    assert "insecure http://" in out.err
    # Subsequent send: no second warning.
    capture(ValueError("second"))
    assert capsys.readouterr().err == ""


def test_http_base_url_with_allow_insecure_does_not_warn(mock_server, clean_env, capsys):
    """Customers running a local proxy or staging-via-http can opt out of
    the warn."""
    init(
        api_key="rg_test",
        base_url=mock_server.url,
        timeout=1.0,
        allow_insecure_http=True,
    )
    capture(ValueError("x"))
    assert "insecure http://" not in capsys.readouterr().err


def test_http_base_url_send_still_succeeds(mock_server, clean_env):
    """HTTP is warned-on but not blocked — keeps local-dev workflows alive."""
    init(api_key="rg_test", base_url=mock_server.url, timeout=1.0)
    assert capture(ValueError("x")) is True


def test_file_scheme_base_url_silently_drops(clean_env, capsys):
    """`file://` and other non-HTTP(S) schemes are refused before urlopen
    is called, so a malicious env injection of
    RUNGUARD_BASE_URL=file:///etc/passwd cannot trigger a file read or
    custom URL opener side effect."""
    init(api_key="rg_test", base_url="file:///etc/passwd", timeout=1.0)
    assert capture(ValueError("x")) is False


def test_ftp_scheme_base_url_silently_drops(clean_env):
    init(api_key="rg_test", base_url="ftp://example.com/", timeout=1.0)
    assert capture(ValueError("x")) is False


def test_gopher_scheme_base_url_silently_drops(clean_env):
    init(api_key="rg_test", base_url="gopher://example.com/", timeout=1.0)
    assert capture(ValueError("x")) is False


def test_https_base_url_does_not_warn(mock_server, clean_env, capsys):
    """No warn when scheme is https — the happy path."""
    # We can't easily run a real HTTPS server inside the test, so just verify
    # init() doesn't emit on the warn channel. The send may fail (no listener)
    # but the warn behavior is what's under test.
    init(api_key="rg_test", base_url="https://127.0.0.1:1", timeout=0.2)
    capture(ValueError("x"))
    assert "insecure http://" not in capsys.readouterr().err


def test_ssl_error_returns_false_does_not_raise(monkeypatch, clean_env):
    """A TLS verification failure (corporate-proxy MITM, expired cert) must
    surface as False, not propagate to the caller's app."""
    import ssl
    import urllib.request

    def raising_urlopen(*args, **kwargs):
        raise ssl.SSLError("CERTIFICATE_VERIFY_FAILED")

    monkeypatch.setattr(urllib.request, "urlopen", raising_urlopen)
    init(api_key="rg_test", base_url="https://example.invalid", timeout=1.0)
    assert capture(ValueError("x")) is False


def test_user_agent_is_cached_across_sends(configured_sdk):
    """python_version() doesn't change at runtime. The UA string is computed
    once and reused — verified by checking that two captures produce
    identical UA strings on the wire."""
    capture(ValueError("first"))
    capture(ValueError("second"))
    uas = {r["headers"]["user-agent"] for r in configured_sdk.requests()}
    assert len(uas) == 1


def test_user_agent_cache_invalidated_on_reinit(configured_sdk):
    """init() resets the cache so a hypothetical version-spoofing test or
    runtime upgrade doesn't see a stale UA."""
    import sys
    client_module = sys.modules["runguard_sdk.client"]
    capture(ValueError("first"))
    # Force a cache invalidation via re-init.
    init(api_key="rg_test", base_url=configured_sdk.url, timeout=1.0)
    assert client_module._cached_user_agent is None
    capture(ValueError("after-reinit"))
    assert client_module._cached_user_agent is not None
