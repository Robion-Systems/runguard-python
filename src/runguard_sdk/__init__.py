"""
RunGuard SDK — capture runtime errors and send them to RunGuard.

Usage:
    from runguard_sdk import init, capture

    init(api_key="your-api-key")

    try:
        do_work()
    except Exception as err:
        capture(err)
        raise

In asyncio apps (FastAPI, aiohttp, Sanic), use `acapture` instead so the
event loop isn't blocked on the HTTP send:

    await acapture(err)

For hot paths where blocking even briefly is unacceptable, use `capture_sync`:

    capture_sync(err)   # returns immediately; HTTP send runs in a daemon thread
"""

from ._version import SDK_NAME, SDK_VERSION
from .capture import (
    _reset_capture_state_for_testing,
    acapture,
    build_payload,
    capture,
    capture_sync,
)
from .client import _reset_client_state_for_testing, init, send

__version__ = SDK_VERSION

__all__ = [
    "SDK_NAME",
    "SDK_VERSION",
    "__version__",
    "acapture",
    "build_payload",
    "capture",
    "capture_sync",
    "init",
    "send",
    # Test-only helpers — exported so tests can reset module state. Underscore
    # prefix marks them as non-public.
    "_reset_capture_state_for_testing",
    "_reset_client_state_for_testing",
]
