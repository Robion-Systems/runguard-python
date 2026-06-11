"""
Shared fixtures for the runguard test suite.

Centralizes:
- A real in-process HTTP server we can point the SDK at, so transport tests
  hit the actual `urllib.request` code path. No mocking of urllib internals.
- Per-test module-state reset so the global config/warn-once flag doesn't
  leak across tests.
- Env-var snapshot/restore so we can mutate RUNGUARD_* / OTEL_* / etc. without
  contaminating sibling tests.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional

import pytest

import runguard_sdk as runguard
from runguard_sdk import _reset_client_state_for_testing
from runguard_sdk.capture import _reset_capture_state_for_testing

# --- module state reset -----------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_module_state():
    """Run before every test so module-level globals are pristine."""
    _reset_capture_state_for_testing()
    _reset_client_state_for_testing()
    yield
    _reset_capture_state_for_testing()
    _reset_client_state_for_testing()


# --- env-var snapshot/restore -----------------------------------------------

_TRACKED_ENV_KEYS = (
    "RUNGUARD_API_KEY",
    "RUNGUARD_BASE_URL",
    "RUNGUARD_TIMEOUT_MS",
    "RUNGUARD_SERVICE",
    "RUNGUARD_ENV",
    "OTEL_SERVICE_NAME",
    "K_SERVICE",
    "FLY_APP_NAME",
    "ENVIRONMENT",
)


@pytest.fixture
def clean_env(monkeypatch):
    """Drops every RunGuard-relevant env var. Use when service/env detection matters."""
    for key in _TRACKED_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    yield monkeypatch


# --- mock HTTP server -------------------------------------------------------


class _MockServerState:
    """
    Container for the mock-server config + recorded requests. Lives outside
    the request handler so we can mutate it from tests after server start.
    """

    def __init__(self) -> None:
        self.response_status: int = 200
        self.response_body: bytes = b'{"ok":true}'
        self.response_delay_ms: int = 0
        self.hang: bool = False
        # List of recorded requests; each is {method, path, headers, body}.
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()


def _make_handler(state: _MockServerState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            # Silence default access-log noise on test stderr.
            return

        def do_POST(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler API
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw_body.decode("utf-8")) if raw_body else None
            except Exception:
                body = None
            record = {
                "method": self.command,
                "path": self.path,
                # `Headers` is case-insensitive; collapse to a plain dict.
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
                "body_raw": raw_body,
            }
            with state.lock:
                state.requests.append(record)
                # Snapshot under lock so a swap during handling doesn't tear.
                hang = state.hang
                delay_ms = state.response_delay_ms
                status = state.response_status
                response_body = state.response_body

            if hang:
                # Hold the socket open so the SDK has to time out.
                time.sleep(60)
                return
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)

    return Handler


class _DeepBacklogHTTPServer(ThreadingHTTPServer):
    # The stdlib default request_queue_size (listen backlog) is 5. The
    # thread-pool tests open 8+ connections at once; on a slow 2-core CI
    # runner the accept loop can't drain fast enough, the backlog overflows,
    # and Linux silently drops the excess SYN. The client kernel retries
    # after ~1s — past the fixture's 1s SDK timeout — so a random capture()
    # in the burst returns False.
    request_queue_size = 32


class MockServer:
    """Thin wrapper around HTTPServer-on-a-thread with a state knob."""

    def __init__(self) -> None:
        self.state = _MockServerState()
        # Let the kernel pick a free port AS PART OF the server bind itself.
        # The previous pattern (bind a temporary socket → read port → close →
        # re-bind in HTTPServer) had a TOCTOU race: between close and re-bind
        # another process could grab the port. Causes flaky tests on busy CI.
        # ThreadingHTTPServer handles concurrent requests in worker threads —
        # required for the ASGI/acapture parallelism tests, which would
        # otherwise serialize on a single-threaded HTTPServer.
        self._httpd = _DeepBacklogHTTPServer(
            ("127.0.0.1", 0), _make_handler(self.state)
        )
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def configure(
        self,
        *,
        status: int = 200,
        body: bytes = b'{"ok":true}',
        delay_ms: int = 0,
        hang: bool = False,
    ) -> None:
        with self.state.lock:
            self.state.response_status = status
            self.state.response_body = body
            self.state.response_delay_ms = delay_ms
            self.state.hang = hang

    def requests(self) -> list[dict[str, Any]]:
        with self.state.lock:
            return list(self.state.requests)

    def clear(self) -> None:
        with self.state.lock:
            self.state.requests.clear()


@pytest.fixture
def mock_server():
    """A real HTTP server on 127.0.0.1:<random> the SDK can POST to."""
    server = MockServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def configured_sdk(mock_server, clean_env) -> MockServer:
    """SDK initialized to point at the in-process mock server with a 1s timeout."""
    runguard.init(api_key="rg_test", base_url=mock_server.url, timeout=1.0)
    return mock_server


# --- small helpers used across modules --------------------------------------


def raise_and_catch(fn: Callable[[], Any]) -> BaseException:
    """Call `fn`, expect it to raise, return the exception with __traceback__."""
    try:
        fn()
    except BaseException as exc:  # noqa: BLE001 — that's the point
        return exc
    raise AssertionError(f"expected {fn} to raise")
