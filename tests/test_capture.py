"""
Tests for runguard.capture: payload construction, stack synthesis, service/env
detection, metadata coercion, and timestamp handling.

These tests don't touch the network; they only exercise build_payload and
related helpers. HTTP-level tests live in test_client.py.
"""

from __future__ import annotations

import io
import sys
from datetime import datetime, timezone

import pytest

import runguard_sdk as runguard
from runguard_sdk import SDK_NAME, SDK_VERSION, build_payload

from .conftest import raise_and_catch


# ---------------------------------------------------------------------------
# Basics
# ---------------------------------------------------------------------------


def test_extracts_message_and_stack_from_exception():
    err = raise_and_catch(lambda: (_ for _ in ()).throw(ValueError("boom")))
    payload = build_payload(err)
    assert payload["message"] == "boom"
    assert "ValueError: boom" in payload["stack"]
    assert "service" in payload
    assert "env" in payload
    assert payload["timestamp"].startswith("20")


def test_service_and_env_overrides_take_precedence(monkeypatch):
    monkeypatch.setenv("RUNGUARD_SERVICE", "from-env")
    monkeypatch.setenv("RUNGUARD_ENV", "staging")
    payload = build_payload(ValueError("x"), service="my-svc", env="prod")
    assert payload["service"] == "my-svc"
    assert payload["env"] == "prod"


def test_empty_exception_uses_type_name_as_message():
    err = raise_and_catch(lambda: (_ for _ in ()).throw(ValueError()))
    assert build_payload(err)["message"] == "ValueError"


def test_uses_type_name_when_str_returns_empty():
    class WeirdError(Exception):
        def __str__(self) -> str:
            return ""

    err = raise_and_catch(lambda: (_ for _ in ()).throw(WeirdError()))
    assert build_payload(err)["message"] == "WeirdError"


# ---------------------------------------------------------------------------
# Stack synthesis: the cross-language grouping fix
# ---------------------------------------------------------------------------


def test_real_traceback_gets_synthetic_file_line_col_line():
    """Server-side grouping needs `(file:line:col)` — prepend a synthetic
    line that points at the deepest user frame."""

    def deepest():
        raise RuntimeError("kaboom")

    err = raise_and_catch(deepest)
    stack = build_payload(err)["stack"]
    # First non-blank line should be the synthetic frame so the server's
    # groupSignature regex picks it up.
    first = stack.splitlines()[0]
    assert first.startswith("  at <runguard>")
    assert ":" in first
    # The deepest frame's path & line must be embedded.
    assert "test_capture.py" in first
    # The original traceback is preserved verbatim afterwards.
    assert "Traceback (most recent call last):" in stack
    assert "RuntimeError: kaboom" in stack


def test_non_exception_capture_synthesizes_a_full_stack():
    """`capture('something')` must yield a stack with at least one
    (file:line:col) frame so messages from different sites don't collapse."""
    payload = build_payload("plain string raise")
    stack = payload["stack"]
    assert "plain string raise" in stack
    # Synthetic frame includes a real file path + line number.
    assert "at <runguard>" in stack
    # And the user's file is identifiable — this test file's name.
    assert "test_capture.py" in stack


def test_non_exception_strips_sdk_frames():
    """The synthesized stack should not contain any frames inside the SDK
    itself — those would be useless for the user and would all be the same
    file:line, collapsing groups."""
    payload = build_payload({"code": "E_FOO"})
    for line in payload["stack"].splitlines():
        # No SDK paths anywhere in the synthesized frames.
        assert "runguard_sdk/capture.py" not in line
        assert "runguard_sdk/client.py" not in line


def test_two_different_call_sites_produce_different_synthetic_top_frames():
    """Critical: this is exactly the bug the synthetic frame fixes."""

    def site_a():
        return build_payload(RuntimeError("same message"))

    def site_b():
        return build_payload(RuntimeError("same message"))

    a = site_a()
    b = site_b()
    # The deepest user frame for site_a/site_b is each function — different
    # lineno → different synthetic-frame line → different server signature.
    a_first = a["stack"].splitlines()[0]
    b_first = b["stack"].splitlines()[0]
    assert a_first != b_first


# ---------------------------------------------------------------------------
# Non-Exception captures
# ---------------------------------------------------------------------------


def test_handles_plain_string():
    payload = build_payload("something broke")
    assert payload["message"] == "something broke"


def test_handles_dict_with_repr_message():
    payload = build_payload({"code": "E_FOO", "detail": "x"})
    assert "E_FOO" in payload["message"]


def test_handles_none():
    payload = build_payload(None)
    assert payload["message"] == "None"


def test_handles_bytes():
    payload = build_payload(b"\x00\x01\x02")
    assert isinstance(payload["message"], str)


def test_handles_int():
    payload = build_payload(42)
    assert payload["message"] == "42"


def test_object_with_failing_str_falls_back_to_repr():
    class Trouble:
        def __str__(self) -> str:
            raise RuntimeError("nope")

        def __repr__(self) -> str:
            return "Trouble()"

    payload = build_payload(Trouble())
    assert payload["message"] == "Trouble()"


def test_object_with_failing_str_and_repr_does_not_crash():
    class Worse:
        def __str__(self) -> str:
            raise RuntimeError("no str")

        def __repr__(self) -> str:
            raise RuntimeError("no repr either")

    # Must not raise.
    payload = build_payload(Worse())
    assert "unstringifiable" in payload["message"]


# ---------------------------------------------------------------------------
# Env detection
# ---------------------------------------------------------------------------


def test_env_runguard_wins(clean_env):
    clean_env.setenv("RUNGUARD_ENV", "staging-eu")
    clean_env.setenv("ENVIRONMENT", "production")
    assert build_payload(ValueError("x"))["env"] == "staging-eu"


def test_env_environment_fallback(clean_env):
    clean_env.setenv("ENVIRONMENT", "uat")
    assert build_payload(ValueError("x"))["env"] == "uat"


def test_env_default_production(clean_env):
    assert build_payload(ValueError("x"))["env"] == "production"


def test_env_legacy_ENV_no_longer_consulted(clean_env):
    """Pre-1.0 consulted `ENV`; it's removed because it collides with too many
    other tools (notably shell ENV-var pickers and Heroku-style config)."""
    clean_env.setenv("ENV", "this-should-not-be-used")
    assert build_payload(ValueError("x"))["env"] == "production"


# ---------------------------------------------------------------------------
# Service detection
# ---------------------------------------------------------------------------


def test_service_runguard_wins_over_otel(clean_env):
    clean_env.setenv("RUNGUARD_SERVICE", "svc-rg")
    clean_env.setenv("OTEL_SERVICE_NAME", "svc-otel")
    assert build_payload(ValueError("x"))["service"] == "svc-rg"


def test_service_otel_fallback(clean_env):
    clean_env.setenv("OTEL_SERVICE_NAME", "svc-otel")
    assert build_payload(ValueError("x"))["service"] == "svc-otel"


def test_service_k_service_cloud_run(clean_env):
    clean_env.setenv("K_SERVICE", "svc-cloudrun")
    assert build_payload(ValueError("x"))["service"] == "svc-cloudrun"


def test_service_fly_app_name(clean_env):
    clean_env.setenv("FLY_APP_NAME", "svc-fly")
    assert build_payload(ValueError("x"))["service"] == "svc-fly"


def test_service_fallback_app_warns_once(clean_env, capsys):
    assert build_payload(ValueError("x"))["service"] == "app"
    err = capsys.readouterr().err
    assert "[runguard]" in err
    # Second call must not re-warn — module-level once flag.
    assert build_payload(ValueError("y"))["service"] == "app"
    assert capsys.readouterr().err == ""


# ---------------------------------------------------------------------------
# Timestamps
# ---------------------------------------------------------------------------


def test_timestamp_default_is_now_utc():
    ts = build_payload(ValueError("x"))["timestamp"]
    # ISO 8601 with offset.
    parsed = datetime.fromisoformat(ts)
    assert parsed.tzinfo is not None


def test_timestamp_accepts_string_override():
    payload = build_payload(ValueError("x"), timestamp="2026-01-02T03:04:05+00:00")
    assert payload["timestamp"] == "2026-01-02T03:04:05+00:00"


def test_timestamp_accepts_aware_datetime():
    when = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert build_payload(ValueError("x"), timestamp=when)["timestamp"] == when.isoformat()


def test_timestamp_naive_datetime_is_assumed_utc():
    """Naive datetimes are ambiguous in spec; we choose UTC over raising
    because the SDK contract is 'never raises'."""
    when = datetime(2026, 1, 2, 3, 4, 5)
    out = build_payload(ValueError("x"), timestamp=when)["timestamp"]
    assert out.endswith("+00:00")


# ---------------------------------------------------------------------------
# Auto-attached metadata
# ---------------------------------------------------------------------------


def test_auto_metadata_includes_sdk_name_and_version():
    md = build_payload(ValueError("x"))["metadata"]
    assert md["sdk_name"] == SDK_NAME
    assert md["sdk_version"] == SDK_VERSION


def test_auto_metadata_includes_runtime_and_platform_and_pid():
    md = build_payload(ValueError("x"))["metadata"]
    assert md["sdk_runtime"].startswith("python-")
    assert md["sdk_platform"]  # non-empty
    assert md["sdk_pid"] == str(__import__("os").getpid())


def test_user_metadata_overrides_auto_on_conflict():
    md = build_payload(
        ValueError("x"),
        metadata={"sdk_version": "spoofed", "custom": "v"},
    )["metadata"]
    assert md["sdk_version"] == "spoofed"
    assert md["custom"] == "v"


def test_metadata_coercion_complex_types_become_strings():
    md = build_payload(
        ValueError("x"),
        metadata={
            "uuid_like": object(),
            "as_list": [1, 2, 3],
            "as_dict": {"nested": "value"},
        },
    )["metadata"]
    assert isinstance(md["uuid_like"], str)
    assert isinstance(md["as_list"], str)
    assert isinstance(md["as_dict"], str)


def test_metadata_none_values_are_dropped():
    md = build_payload(
        ValueError("x"),
        metadata={"keep": "yes", "drop_none": None},
    )["metadata"]
    assert md["keep"] == "yes"
    assert "drop_none" not in md


def test_metadata_bool_passes_through():
    md = build_payload(ValueError("x"), metadata={"is_test": True})["metadata"]
    assert md["is_test"] is True


def test_metadata_numbers_pass_through():
    md = build_payload(
        ValueError("x"),
        metadata={"count": 42, "fraction": 3.14},
    )["metadata"]
    assert md["count"] == 42
    assert md["fraction"] == 3.14


# ---------------------------------------------------------------------------
# Special exception types
# ---------------------------------------------------------------------------


def test_exception_chaining_via_raise_from():
    """Both the cause and the wrapping exception should be visible in the stack."""

    def inner():
        raise ValueError("inner cause")

    def outer():
        try:
            inner()
        except ValueError as cause:
            raise RuntimeError("outer wrap") from cause

    err = raise_and_catch(outer)
    stack = build_payload(err)["stack"]
    assert "inner cause" in stack
    assert "outer wrap" in stack
    # `raise from` formats as "The above exception was the direct cause of …".
    assert "direct cause" in stack


def test_keyboard_interrupt_captured_safely():
    err = raise_and_catch(lambda: (_ for _ in ()).throw(KeyboardInterrupt("ctrl-c")))
    payload = build_payload(err)
    assert payload["message"] == "ctrl-c"
    assert "KeyboardInterrupt" in payload["stack"]


def test_system_exit_captured_safely():
    err = raise_and_catch(lambda: (_ for _ in ()).throw(SystemExit(2)))
    payload = build_payload(err)
    # SystemExit(int) stringifies as "2"; we accept either.
    assert payload["message"] in ("2", "SystemExit")


def test_asyncio_cancelled_error_captured():
    import asyncio

    err = raise_and_catch(lambda: (_ for _ in ()).throw(asyncio.CancelledError("cancelled")))
    payload = build_payload(err)
    assert "CancelledError" in payload["stack"]


def test_custom_exception_class_with_extra_attrs():
    class BillingError(Exception):
        def __init__(self, customer_id: str, msg: str) -> None:
            super().__init__(msg)
            self.customer_id = customer_id

    err = raise_and_catch(
        lambda: (_ for _ in ()).throw(BillingError("cus_123", "payment failed")),
    )
    assert build_payload(err)["message"] == "payment failed"


# ---------------------------------------------------------------------------
# Encoding / large input / pathological inputs
# ---------------------------------------------------------------------------


def test_non_ascii_message():
    err = raise_and_catch(lambda: (_ for _ in ()).throw(ValueError("café 日本語 🚨")))
    payload = build_payload(err)
    assert "café" in payload["message"]
    assert "日本語" in payload["message"]
    assert "🚨" in payload["message"]


def test_very_long_message_passes_through():
    """SDK does not truncate; server does. Verify we transmit the full string."""
    big = "x" * 100_000
    payload = build_payload(ValueError(big))
    assert payload["message"] == big


def test_pickled_exception_without_traceback():
    """An exception un-pickled from a queue loses its __traceback__."""
    import pickle

    original = raise_and_catch(lambda: (_ for _ in ()).throw(ValueError("from worker")))
    revived = pickle.loads(pickle.dumps(original))
    # __traceback__ is None on un-pickle; capture must still produce a stack.
    payload = build_payload(revived)
    assert "ValueError" in payload["stack"]
    assert "from worker" in payload["stack"]


def test_object_with_no_traceback_attribute():
    class NoTb(Exception):
        pass

    err = NoTb("hi")
    # Synthetic: no __traceback__ assigned since the exception wasn't raised.
    err.__traceback__ = None
    payload = build_payload(err)
    assert "NoTb" in payload["stack"]
    assert "hi" in payload["stack"]


def test_exception_with_garbage_traceback_attribute_does_not_crash():
    """Some older libs (notably the `exceptiongroup` backport on 3.10-) set
    __traceback__ to a non-traceback. CPython 3.11+ rejects this at the
    attribute setter, but we keep a defensive `hasattr(tb, tb_frame)` check
    in the SDK for older runtimes. Skip if the current interpreter validates."""
    err = ValueError("garbage tb")
    try:
        err.__traceback__ = "this is not a traceback"  # type: ignore[assignment]
    except TypeError:
        pytest.skip("Python validates __traceback__ at the setter on this version")
    payload = build_payload(err)
    assert "ValueError" in payload["stack"]
    assert "garbage tb" in payload["stack"]


def test_circular_reference_in_metadata_does_not_crash():
    a: dict = {"name": "a"}
    a["self"] = a
    payload = build_payload(ValueError("x"), metadata={"loop": a})
    # The value is stringified — repr of a circular dict is implementation-
    # defined but must produce *something* and not raise.
    assert isinstance(payload["metadata"]["loop"], str)


def test_payload_is_json_serializable_for_all_metadata_types():
    """Whatever build_payload returns must survive json.dumps so client.send
    can transmit it. This is the contract the coercion layer guarantees."""
    import json

    payload = build_payload(
        ValueError("x"),
        metadata={
            "str": "a",
            "int": 1,
            "float": 1.5,
            "bool": True,
            "none": None,
            "list": [1, 2],
            "dict": {"nested": 1},
            "obj": object(),
        },
    )
    # Must not raise.
    json.dumps(payload)


# ---------------------------------------------------------------------------
# Post-review hardening: redaction, JSON metadata, stack cap, collect toggles
# ---------------------------------------------------------------------------


def test_redact_strips_github_personal_access_token_from_message():
    """Bearer tokens, GitHub PATs, OpenAI/Anthropic keys, AWS access keys,
    and named *_KEY/_TOKEN/_SECRET env assignments are stripped before
    transmission. Server-side redaction is best effort; client-side is
    defense in depth."""
    leaky = "auth failed for ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    payload = build_payload(ValueError(leaky))
    assert "ghp_" not in payload["message"]
    assert "[REDACTED]" in payload["message"]


def test_redact_strips_bearer_token():
    payload = build_payload(ValueError("Authorization: Bearer eyJabcDEFghi.JKLmno-PQR"))
    assert "eyJ" not in payload["message"]
    assert "[REDACTED]" in payload["message"]


def test_redact_strips_openai_anthropic_key():
    payload = build_payload(ValueError("sk-abcdefghijklmnopqrstuvwx"))
    assert "sk-" not in payload["message"]


def test_redact_strips_aws_access_key_id():
    payload = build_payload(ValueError("creds AKIA1234567890ABCDEF rejected"))
    assert "AKIA1234567890ABCDEF" not in payload["message"]


def test_redact_strips_named_env_assignment():
    payload = build_payload(
        ValueError("Config: ANTHROPIC_API_KEY=sk-secret-here failed to load")
    )
    assert "sk-secret-here" not in payload["message"]


def test_redact_strips_generic_env_assignment_with_key_token_secret_suffix():
    payload = build_payload(ValueError("MY_DB_PASSWORD=supersecret123 invalid"))
    assert "supersecret123" not in payload["message"]


def test_redact_strips_user_pass_in_url():
    payload = build_payload(
        ValueError("connect failed: user:pa55w0rd@db.internal:5432")
    )
    assert "pa55w0rd" not in payload["message"]


def test_redact_applies_to_stack_too():
    """A bearer token in a stack frame's source line — common Sentry-style leak."""
    try:
        # The token appears in a literal that the traceback will capture.
        token = "Bearer sk-shouldNotShipToRunguardEver"  # noqa: S105
        raise ValueError(f"unauthorized with {token}")
    except ValueError as err:
        payload = build_payload(err)
    assert "sk-shouldNotShipToRunguardEver" not in payload["stack"]


def test_redact_applies_to_user_metadata_strings():
    payload = build_payload(
        ValueError("x"),
        metadata={"request_authorization": "Bearer eyJredactme.xyz"},
    )
    assert "eyJredactme" not in payload["metadata"]["request_authorization"]


def test_redact_can_be_disabled_at_init(monkeypatch, clean_env):
    """Customers who've audited their captures may opt out."""
    import runguard_sdk as runguard
    runguard.init(api_key="rg_test", base_url="https://example.invalid", redact=False)
    payload = build_payload(ValueError("auth: Bearer eyJleakOnPurpose"))
    assert "Bearer eyJleakOnPurpose" in payload["message"]


def test_redact_disable_then_enable_round_trips(clean_env):
    """A second init() with redact=True restores redaction."""
    import runguard_sdk as runguard
    runguard.init(api_key="rg_test", base_url="https://example.invalid", redact=False)
    assert "Bearer x" in build_payload(ValueError("Bearer xyzlongenoughstring"))["message"]
    runguard.init(api_key="rg_test", base_url="https://example.invalid", redact=True)
    assert "[REDACTED]" in build_payload(ValueError("Bearer xyzlongenoughstring"))["message"]


# ---- collect_hostname / collect_platform opt-outs --------------------------


def test_collect_hostname_disabled_omits_field(clean_env):
    import runguard_sdk as runguard
    runguard.init(
        api_key="rg_test", base_url="https://example.invalid", collect_hostname=False
    )
    md = build_payload(ValueError("x"))["metadata"]
    assert "sdk_hostname" not in md


def test_collect_platform_disabled_omits_field(clean_env):
    import runguard_sdk as runguard
    runguard.init(
        api_key="rg_test", base_url="https://example.invalid", collect_platform=False
    )
    md = build_payload(ValueError("x"))["metadata"]
    assert "sdk_platform" not in md


def test_collect_toggles_default_on_after_reset(clean_env):
    """Module-state reset (autouse fixture) restores defaults each test."""
    md = build_payload(ValueError("x"))["metadata"]
    assert "sdk_hostname" in md
    assert "sdk_platform" in md


# ---- bool / int ordering invariant -----------------------------------------


def test_bool_metadata_serialized_as_json_boolean_not_int():
    """isinstance check ordering: bool MUST be tested before int because
    `bool` is a subclass of `int` in Python (True == 1, False == 0). If the
    int check ran first, `True` would be reclassified as the int 1, and
    json.dumps(True) → "true" vs json.dumps(1) → "1" diverges silently."""
    import json
    payload = build_payload(ValueError("x"), metadata={"flag_true": True, "flag_false": False})
    md = payload["metadata"]
    # Identity check, not equality — bool(True) == int(1) by Python semantics
    # but `is True` distinguishes them.
    assert md["flag_true"] is True
    assert md["flag_false"] is False
    # Confirm JSON serialization preserves the boolean shape, not the int form.
    rendered = json.dumps(md)
    assert '"flag_true": true' in rendered
    assert '"flag_false": false' in rendered


# ---- JSON-coerced nested metadata (parity with JS SDK) ---------------------


def test_metadata_dict_value_serialized_as_json_not_python_repr():
    """Pre-fix path used _safe_str which produced Python repr like
    "{'a': 1}". JS SDK produces JSON `{"a":1}`. Match the JS shape so
    metadata strings parse on both sides."""
    payload = build_payload(ValueError("x"), metadata={"shape": {"a": 1, "b": "two"}})
    serialized = payload["metadata"]["shape"]
    # Valid JSON, not Python repr.
    import json
    parsed = json.loads(serialized)
    assert parsed == {"a": 1, "b": "two"}


def test_metadata_list_value_serialized_as_json():
    payload = build_payload(ValueError("x"), metadata={"items": [1, "two", 3.0]})
    serialized = payload["metadata"]["items"]
    import json
    assert json.loads(serialized) == [1, "two", 3.0]


def test_metadata_custom_object_falls_back_via_default_str():
    """json.dumps(default=str) handles objects with str() but no __json__.
    Plain object() stringifies to '<object object at 0x...>'."""
    payload = build_payload(ValueError("x"), metadata={"opaque": object()})
    assert isinstance(payload["metadata"]["opaque"], str)
    assert "object" in payload["metadata"]["opaque"]


# ---- synthesized stack cap -------------------------------------------------


def test_synthesized_stack_is_capped(monkeypatch):
    """Without a cap, a deeply nested middleware chain calling capture('msg')
    would ship hundreds of useless frames. We cap at _MAX_SYNTHESIZED_FRAMES.

    Verify by constructing a recursive call chain that calls build_payload
    near the top of the stack."""
    import sys
    capture_module = sys.modules["runguard_sdk.capture"]
    monkeypatch.setattr(capture_module, "_MAX_SYNTHESIZED_FRAMES", 5)

    def recurse(n: int):
        if n == 0:
            return build_payload("from deep stack")
        return recurse(n - 1)

    payload = recurse(50)
    file_lines = [
        line for line in payload["stack"].splitlines()
        if line.lstrip().startswith('File "')
    ]
    # At most _MAX_SYNTHESIZED_FRAMES `File "..."` entries.
    assert len(file_lines) <= 5


# ---- cached platform -------------------------------------------------------


def test_cached_platform_only_calls_platform_platform_once(monkeypatch):
    """platform.platform() is moderately expensive (reads /proc on Linux,
    runs uname on POSIX). Cache it after first computation."""
    import platform as _platform
    import sys
    capture_module = sys.modules["runguard_sdk.capture"]

    call_count = {"n": 0}
    real_platform = _platform.platform

    def counting_platform():
        call_count["n"] += 1
        return real_platform()

    monkeypatch.setattr(_platform, "platform", counting_platform)
    # Force the cache to be empty for this test (autouse reset already does
    # this, but be explicit).
    capture_module._cached_platform = None

    for _ in range(5):
        build_payload(ValueError("x"))
    assert call_count["n"] == 1
