import os
import sys

import httpx
import pytest

# Run from the backend root: `pytest tests/` — make `app` importable and keep logs/ local.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)


async def _no_network(request: httpx.Request) -> httpx.Response:
    raise RuntimeError(f"real network call blocked in tests: {request.method} {request.url.host}")


@pytest.fixture(autouse=True)
def _block_real_http(monkeypatch):
    """Safety net: any httpx.AsyncClient a test forgot to fake fails instead of calling Tebra / Supabase / Twilio.
    Tests that want HTTP (tests/test_hot_path_calls.py) install their own MockTransport on top."""
    real = httpx.AsyncClient

    class _Blocked(real):
        def __init__(self, *a, **kw):
            kw["transport"] = httpx.MockTransport(_no_network)
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", _Blocked)
    from app.core import http as core_http
    core_http.reset_clients_for_tests()
    yield
    core_http.reset_clients_for_tests()
