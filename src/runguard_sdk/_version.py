"""Single source of truth for SDK name and version.

Kept in its own module so capture.py and client.py can import it without
introducing a circular dependency between them.
"""

SDK_NAME = "runguard-sdk"
SDK_VERSION = "1.0.0"
