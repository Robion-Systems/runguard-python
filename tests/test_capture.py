import os
import pytest
from runguard import build_payload, capture, capture_sync, init


def test_build_payload_from_exception():
    err = ValueError("boom")
    payload = build_payload(err)
    assert payload["message"] == "boom"
    assert "stack" in payload
    assert "ValueError" in payload["stack"]
    assert "service" in payload
    assert "env" in payload
    assert payload["timestamp"].startswith("20")


def test_build_payload_overrides(monkeypatch):
    monkeypatch.setenv("RUNGUARD_SERVICE", "from-env")
    monkeypatch.setenv("RUNGUARD_ENV", "staging")
    payload = build_payload(ValueError("x"), service="my-svc", env="prod")
    assert payload["service"] == "my-svc"
    assert payload["env"] == "prod"


def test_build_payload_non_exception():
    payload = build_payload("something broke")
    assert payload["message"] == "something broke"


def test_capture_returns_false_when_no_api_key():
    init(api_key="")
    assert capture(ValueError("test")) is False


def test_capture_sync_does_not_raise():
    init(api_key="")
    capture_sync(ValueError("test"))
