"""
Normalise a Vapi call transcript for storage (call_logs.transcript / inbound_calls.transcript, migration 009).

Input: a Vapi end-of-call-report `message` (webhook) or a Vapi GET /call/{id} body (backfill).
Output shape (jsonb): [{"role": "agent"|"patient", "text": str, "t": float|None}]
  - t = seconds from call start, 1 decimal, None when unknown.
  - system prompt, tool calls and tool results are never stored.
  - capped at MAX_MESSAGES items / MAX_TEXT chars per item / MAX_TOTAL_CHARS overall; a cut transcript
    ends with an agent line TRUNCATED_MARKER.

Pure and never raises: anything unexpected gives None (= "not saved"), so the webhook path is safe.
Transcripts hold PHI — callers log only the line count, never the text.
"""

from __future__ import annotations

import math
import re
from datetime import datetime

TRUNCATED_MARKER = "[transcript truncated]"
MAX_MESSAGES = 600
MAX_TEXT = 4000
MAX_TOTAL_CHARS = 150_000      # keeps the jsonb around/below ~200 KB

_ROLES = {
    "bot": "agent", "assistant": "agent", "agent": "agent", "ai": "agent",
    "user": "patient", "customer": "patient", "patient": "patient", "human": "patient",
}
# "AI: hello" / "User: hi" lines of the plain-text transcript
_TEXT_LINE = re.compile(r"^\s*(ai|assistant|bot|agent|user|customer|patient|human)\s*:\s?(.*)$", re.IGNORECASE)


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _parse_iso(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip())
    except ValueError:
        return None


def _started_at(src: dict) -> str | None:
    return src.get("startedAt") or _dict(src.get("call")).get("startedAt") or None


def _ended_at(src: dict) -> str | None:
    return src.get("endedAt") or _dict(src.get("call")).get("endedAt") or None


def extract_call_times(src: dict) -> tuple[str | None, str | None, int | None]:
    """(started_at ISO, ended_at ISO, duration_seconds). Same sources and math as /vapi-webhook:
    message.startedAt or call.startedAt; duration = int(ended - started). Unparseable times -> None."""
    try:
        if not isinstance(src, dict):
            return None, None, None
        started_raw, ended_raw = _started_at(src), _ended_at(src)
        s, e = _parse_iso(started_raw), _parse_iso(ended_raw)
        duration = int((e - s).total_seconds()) if s and e else None
        return (started_raw if s else None), (ended_raw if e else None), duration
    except Exception:
        return None, None, None


def _offset_seconds(m: dict, start_ms: float | None) -> float | None:
    t = m.get("secondsFromStart")
    if not isinstance(t, (int, float)) or isinstance(t, bool):
        t = None
        at = m.get("time")
        if start_ms is not None and isinstance(at, (int, float)) and not isinstance(at, bool):
            t = (at - start_ms) / 1000.0
    if t is None or not math.isfinite(t) or t < 0:
        return None
    return round(float(t), 1)


def _clean(text: str) -> str:
    """Trimmed text the DB can store as jsonb: no NUL chars (Postgres rejects \\u0000 with 22P05) and no
    lone UTF-16 surrogates (not encodable as UTF-8)."""
    text = text.replace("\x00", "").encode("utf-8", "ignore").decode("utf-8")
    return text.strip()


def _message_text(m: dict) -> str:
    text = m.get("message")
    if not isinstance(text, str):
        text = m.get("content")
    return _clean(text) if isinstance(text, str) else ""


def _from_messages(messages, start_ms: float | None) -> list[dict]:
    if not isinstance(messages, list):
        return []
    out = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = _ROLES.get(str(m.get("role") or "").strip().lower())
        text = _message_text(m)
        if role and text:
            out.append({"role": role, "text": text, "t": _offset_seconds(m, start_ms)})
    return out


def _from_text(transcript) -> list[dict]:
    if not isinstance(transcript, str):
        return []
    out: list[dict] = []
    for raw in transcript.splitlines():
        line = _clean(raw)
        if not line:
            continue
        hit = _TEXT_LINE.match(line)
        if hit:
            text = hit.group(2).strip()
            if text:
                out.append({"role": _ROLES[hit.group(1).lower()], "text": text, "t": None})
        elif out:   # continuation line: keep it with the previous speaker
            out[-1]["text"] = f"{out[-1]['text']} {line}"
    return out


def _cap(items: list[dict]) -> list[dict]:
    """At most MAX_MESSAGES items / MAX_TOTAL_CHARS chars; the marker is added only when lines were cut."""
    if len(items) > MAX_MESSAGES:
        items = items[:MAX_MESSAGES - 1]
        cut = True
    else:
        cut = False
    out, total = [], 0
    for item in items:
        text = item["text"][:MAX_TEXT]
        if total + len(text) > MAX_TOTAL_CHARS:
            cut = True
            break
        out.append({**item, "text": text})
        total += len(text)
    if cut:
        out.append({"role": "agent", "text": TRUNCATED_MARKER, "t": None})
    return out


def extract_transcript(src: dict) -> list[dict] | None:
    """Normalised transcript from a webhook report or a GET /call body; None when there is nothing to save.
    Reads artifact.messages, then messages (also under `call`), then the plain-text transcript."""
    try:
        if not isinstance(src, dict):
            return None
        call = _dict(src.get("call"))
        start = _parse_iso(_started_at(src))
        start_ms = start.timestamp() * 1000.0 if start else None
        for messages in (_dict(src.get("artifact")).get("messages"), src.get("messages"),
                         _dict(call.get("artifact")).get("messages"), call.get("messages")):
            items = _from_messages(messages, start_ms)
            if items:
                return _cap(items)
        for text in (_dict(src.get("artifact")).get("transcript"), src.get("transcript"),
                     _dict(call.get("artifact")).get("transcript")):
            items = _from_text(text)
            if items:
                return _cap(items)
        return None
    except Exception:
        return None
