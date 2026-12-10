"""
POST /api/v1/sms/test-chat/reply — dashboard "SMS agent test" chat (SANDBOX). NOT a Vapi tool.

Same Elliot (prompt, rules, guard, tools code) on a made-up texter; nothing is sent and nothing is written
(logic: app/sms_agent/sandbox.py, contract: tests/sms_agent/TESTCHAT_SPEC.md).

Auth: header X-SMS-Test-Key == env SMS_TEST_KEY (constant-time). SMS_TEST_KEY empty or < 16 chars -> 404 (off).
Limits: 30 requests / minute (whole process), <= 60 history turns, <= 10 new texts, <= 1600 chars per text,
<= 40k chars per chat, model only from sandbox.allowed_models(), body <= 256 KB (413, checked on Content-Length
AND while reading, before any JSON parse), `state` <= 64k chars serialized (422), fixed clock within +-2 years (400).
The body is parsed AFTER the auth check (so a 404 / 401 never leaks validation details).
Feature off: EVERY method on /sms/test-chat and anything under it answers FastAPI's own 404 (no 405 / 307 leak).
`state` is signed (HMAC-SHA256, key derived from SMS_TEST_KEY, field "_sig"); a missing / wrong signature = the
chat memory is dropped (fresh start, note in gate.note). The browser echoes `state` opaquely, so it needs nothing.
"""

from __future__ import annotations

import hmac
import json
import time
from collections import deque
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core import config as cfg
from app.core.logger import logger
from app.sms_agent import sandbox

router = APIRouter(tags=["SMS"])

MIN_KEY_CHARS = 16
RATE_PER_MIN = 30
MAX_TURNS = 60
MAX_NEW_TEXTS = 10
MAX_TEXT_CHARS = 1600
MAX_CHAT_CHARS = 40_000
MAX_BODY_BYTES = 256 * 1024
MAX_STATE_CHARS = sandbox.STATE_MAX_CHARS        # 64k
ALL_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
_HITS: deque = deque()


class _M(BaseModel):
    model_config = ConfigDict(extra="ignore")


class UpcomingVisit(_M):
    days_from_now: int = Field(3, ge=0, le=60)
    time: str = Field("10:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    clinician: str | None = Field(None, max_length=80)
    clinic: Literal["Laguna Niguel", "Dana Point", "Mission Viejo"] | None = None


class SecondPerson(_M):
    first_name: str = Field(..., min_length=1, max_length=40)


class Scenario(_M):
    kind: Literal[sandbox.KINDS]  # type: ignore[valid-type]
    first_name: str = Field("Sam", max_length=40)
    last_name: str | None = Field(None, max_length=40)
    clinic: Literal["Laguna Niguel", "Dana Point", "Mission Viejo"] = "Laguna Niguel"
    service: str = Field("Physical Therapy", max_length=60)
    referral: str | None = Field(None, max_length=200)
    upcoming_visit: UpcomingVisit | None = None
    second_person: SecondPerson | None = None


class Clock(_M):
    mode: Literal["now", "fixed"] = "now"
    iso_pacific: str | None = Field(None, max_length=40)


class Turn(_M):
    role: Literal["user", "assistant"]
    text: str = Field(..., max_length=MAX_TEXT_CHARS)
    at: str | None = Field(None, max_length=40)


class TestChatIn(_M):
    scenario: Scenario
    clock: Clock = Clock()
    model: str | None = Field(None, max_length=60)
    history: list[Turn] = Field(default_factory=list, max_length=MAX_TURNS)
    new_texts: list[str] = Field(..., min_length=1, max_length=MAX_NEW_TEXTS)
    memory_summary: str | None = Field(None, max_length=4000)
    state: dict | None = None          # opaque: echo the last response's `state` (contract addendum)


def _err(status: int, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": detail})


def _key_ok(given: str | None) -> bool:
    want = cfg.SMS_TEST_KEY or ""
    return bool(given) and hmac.compare_digest(str(given).encode(), want.encode())


def _rate_ok(now: float | None = None) -> bool:
    now = time.monotonic() if now is None else now
    while _HITS and now - _HITS[0] > 60:
        _HITS.popleft()
    if len(_HITS) >= RATE_PER_MIN:
        return False
    _HITS.append(now)
    return True


class _TooBig(Exception):
    pass


async def _read_capped(request: Request) -> bytes:
    """Body bytes, but stop (413) as soon as more than MAX_BODY_BYTES arrive (a lying / missing Content-Length)."""
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > MAX_BODY_BYTES:
            raise _TooBig
    return bytes(buf)


_TOO_BIG = f"This chat is too big to send (over {MAX_BODY_BYTES // 1024} KB). Start a new chat."


# One catch-all for the whole /sms/test-chat prefix, every method: while the feature is off it answers exactly
# like an unknown route (404 {"detail": "Not Found"}); no 405 for GET / PUT and no 307 for a trailing slash.
@router.api_route("/sms/test-chat", methods=ALL_METHODS, include_in_schema=False)
@router.api_route("/sms/test-chat/{rest:path}", methods=ALL_METHODS, include_in_schema=False)
async def sms_test_chat_reply(request: Request, rest: str = ""):
    rid = str(uuid4())[:8]
    if len(cfg.SMS_TEST_KEY or "") < MIN_KEY_CHARS or request.method != "POST" or rest != "reply":
        return _err(404, "Not Found")
    if not _key_ok(request.headers.get("x-sms-test-key")):
        logger.warning("[%s] sms test-chat: bad or missing key", rid)
        return _err(401, "bad test key")
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            if int(cl) > MAX_BODY_BYTES:
                return _err(413, _TOO_BIG)
        except ValueError:
            return _err(400, "Bad Content-Length.")
    if not _rate_ok():
        logger.warning("[%s] sms test-chat: rate limited", rid)
        return _err(429, f"Too many test messages (max {RATE_PER_MIN} a minute). Wait a minute and try again.")
    try:
        data = await _read_capped(request)
    except _TooBig:
        logger.warning("[%s] sms test-chat: body over %d bytes", rid, MAX_BODY_BYTES)
        return _err(413, _TOO_BIG)
    try:
        raw = json.loads(data)
    except Exception:              # bad JSON, bad UTF-8, too deep (RecursionError)
        return _err(400, "Body must be JSON.")
    try:
        body = TestChatIn.model_validate(raw)
    except ValidationError as e:
        where = "; ".join(".".join(str(p) for p in er.get("loc", ())) + ": " + str(er.get("msg", ""))
                          for er in e.errors()[:5])
        return _err(422, f"Bad request: {where}")
    if body.state is not None:
        try:
            too_big = len(json.dumps(body.state)) > MAX_STATE_CHARS
        except (TypeError, ValueError, RecursionError):
            too_big = True
        if too_big:
            return _err(422, f"Bad request: state is too big (over {MAX_STATE_CHARS} characters). Start a new chat.")
    for t in body.new_texts:
        if not t.strip():
            return _err(400, "Empty text.")
        if len(t) > MAX_TEXT_CHARS:
            return _err(400, f"A text is longer than {MAX_TEXT_CHARS} characters.")
    total = sum(len(t.text) for t in body.history) + sum(len(t) for t in body.new_texts) + len(body.memory_summary or "")
    if total > MAX_CHAT_CHARS:
        return _err(400, f"This chat is too long (over {MAX_CHAT_CHARS} characters). Start a new chat.")
    if len(body.history) + len(body.new_texts) > MAX_TURNS:
        return _err(400, f"This chat has too many messages (max {MAX_TURNS}). Start a new chat.")
    models = sandbox.allowed_models()
    if body.model and body.model not in models:
        return _err(400, f"Model not allowed. Use one of: {', '.join(models)}.")
    if body.clock.mode == "fixed":
        try:
            sandbox.resolve_clock(body.clock.model_dump())
        except (ValueError, TypeError, OverflowError):
            return _err(400, "clock.iso_pacific must be like 2026-12-13T23:00 (Pacific), within 2 years of today.")
    if body.scenario.kind == "shared_phone" and not body.scenario.second_person:
        body.scenario.second_person = SecondPerson(first_name="Alex")
    req = body.model_dump()
    req["state"], state_ok = sandbox.verify_state(body.state, cfg.SMS_TEST_KEY or "")
    if not state_ok:
        logger.warning("[%s] sms test-chat: state signature missing or wrong, starting fresh", rid)
    try:
        out = await sandbox.run_chat(req, rid=rid)
    except sandbox.NoAIKey:
        return _err(503, "The AI key (OPENAI_API_KEY) is not set on the server.")
    except Exception as e:
        logger.exception("[%s] sms test-chat failed: %s", rid, type(e).__name__)
        return _err(500, "The test chat failed. Try again.")
    out["state"] = sandbox.sign_state(out.get("state"), cfg.SMS_TEST_KEY or "")
    if not state_ok:
        gate = out.setdefault("gate", {"blocked_by": None, "note": None})
        gate["note"] = ((gate.get("note") or "") + " The chat memory (state) sent was not made by this server "
                        "(changed, or from before an update), so this turn started fresh.").strip()
    return out
