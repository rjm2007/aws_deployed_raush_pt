"""
Shared outbound HTTP clients (one keep-alive connection pool per outside system).

Why: opening a new httpx.AsyncClient per request costs a TCP + TLS handshake every time
(~50-300 ms to Supabase / Tebra). One long-lived client per system reuses connections.

Usage (anywhere in app/ or a scheduler):

    from app.core.http import get_client
    r = await get_client("supabase").get(url, headers=..., params=...)
    r = await get_client("tebra").post(TEBRA_URL, content=xml, headers=..., timeout=60.0)  # per-call override

Names: "supabase", "tebra", "twilio", "vapi", "generic" (anything else -> "generic").
Clients are created lazily on first use. Call `await close_clients()` on shutdown
(FastAPI lifespan in app/main.py, end of a scheduler run).

A client is tied to the event loop it was first used on. If the running loop changes
(tests that call asyncio.run() many times, a scheduler that runs a new loop per job),
a fresh client is made for the new loop; the old one belonged to a closed loop and is dropped.
"""

import asyncio

import httpx

# Default timeouts (seconds). A request can still pass its own timeout=... to the call.
_TIMEOUTS: dict[str, float] = {
    "supabase": 20.0,
    "tebra": 60.0,     # GetAppointments for a whole practice week can be slow
    "twilio": 15.0,
    "vapi": 30.0,
    "generic": 30.0,
}
_CONNECT_TIMEOUT = 10.0
_LIMITS = httpx.Limits(max_connections=50, max_keepalive_connections=20, keepalive_expiry=30.0)

# name -> (client, loop it belongs to)
_clients: dict[str, tuple[httpx.AsyncClient, asyncio.AbstractEventLoop | None]] = {}


def _current_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def get_client(name: str = "generic") -> httpx.AsyncClient:
    """Shared keep-alive client for one outside system (created on first use)."""
    key = name if name in _TIMEOUTS else "generic"
    loop = _current_loop()
    entry = _clients.get(key)
    if entry is not None:
        client, owner = entry
        if not client.is_closed and (owner is None or owner is loop):
            return client
    t = _TIMEOUTS[key]
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(t, connect=min(_CONNECT_TIMEOUT, t)),
        limits=_LIMITS,
    )
    _clients[key] = (client, loop)
    return client


async def close_clients() -> None:
    """Close every shared client that belongs to the running loop (safe to call twice)."""
    loop = _current_loop()
    for key, (client, owner) in list(_clients.items()):
        if owner is None or owner is loop:
            try:
                await client.aclose()
            except Exception:
                pass
        _clients.pop(key, None)


def reset_clients_for_tests() -> None:
    """Forget every client without closing it (tests swap httpx.AsyncClient for a mock transport)."""
    _clients.clear()
