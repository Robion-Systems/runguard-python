# RunGuard Python SDK

Capture runtime errors and send them to RunGuard. Graceful: never raises; safe to use in production.

## Install

```bash
pip install runguard
```

## Usage

```python
from runguard import init, capture

init(api_key="your-api-key")

try:
    do_work()
except Exception as err:
    capture(err)
    raise
```

- **`init(api_key=..., base_url=None)`** – Configure once at startup. `base_url` defaults to `https://api.runguard.io`.
- **`capture(error, service=None, env=None, metadata=None)`** – Build payload from the error and send. Returns `True` if sent, `False` otherwise. Never raises.
- **`capture_sync(error, ...)`** – Fire-and-forget; never raises.

## Environment

- `RUNGUARD_API_KEY` – API key (used if `init(api_key=...)` not set).
- `RUNGUARD_BASE_URL` – Ingest base URL.
- `RUNGUARD_ENV` or `ENV` – Environment (e.g. `production`, `staging`); defaults to `production`.
- `RUNGUARD_SERVICE` – Service name; defaults to `app`.

## PyPI

Publish with:

```bash
cd packages/runguard-python
pip install build twine
python -m build
twine upload dist/*
```
