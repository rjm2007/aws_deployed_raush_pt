"""Twilio webhook signature (X-Twilio-Signature): base64(HMAC-SHA1(auth_token, url + sorted key+value pairs))."""

from __future__ import annotations

import base64
import hashlib
import hmac


def compute(url: str, params: list[tuple[str, str]], auth_token: str) -> str:
    data = url + "".join(k + v for k, v in sorted(params))
    mac = hmac.new(auth_token.encode("utf-8"), data.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(mac).decode("ascii")


def candidate_urls(configured_url: str | None, headers, path: str, query: str = "") -> list[str]:
    """URLs Twilio may have signed: SMS_WEBHOOK_URL first, else the public URL rebuilt from
    X-Forwarded-Proto + Host (Caddy in front of uvicorn)."""
    out: list[str] = []
    if configured_url:
        out.append(configured_url)
    host = (headers.get("x-forwarded-host") or headers.get("host") or "").split(",")[0].strip()
    if host:
        proto = (headers.get("x-forwarded-proto") or "https").split(",")[0].strip() or "https"
        url = f"{proto}://{host}{path}" + (f"?{query}" if query else "")
        if url not in out:
            out.append(url)
    return out


def is_valid(signature: str | None, urls: list[str], params: list[tuple[str, str]], auth_token: str | None) -> bool:
    if not signature or not auth_token or not urls:
        return False
    return any(hmac.compare_digest(compute(u, params, auth_token), signature) for u in urls)
