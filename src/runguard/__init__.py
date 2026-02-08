"""
RunGuard SDK – capture runtime errors and send them to RunGuard.

Usage:
    from runguard import init, capture

    init(api_key="your-api-key")

    try:
        do_work()
    except Exception as err:
        capture(err)
        raise
"""

from .client import init, send
from .capture import build_payload, capture, capture_sync

__all__ = [
    "init",
    "capture",
    "capture_sync",
    "send",
    "build_payload",
]
