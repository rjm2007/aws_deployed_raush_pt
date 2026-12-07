"""app/services/call_transcript.py: Vapi report / GET /call body -> stored transcript list (pure, never raises)."""

import json

import pytest

from app.services.call_transcript import (
    MAX_MESSAGES,
    MAX_TEXT,
    MAX_TOTAL_CHARS,
    TRUNCATED_MARKER,
    extract_call_times,
    extract_transcript,
)

STARTED = "2026-12-01T17:00:00.000Z"
ENDED = "2026-12-01T17:03:05.500Z"
START_MS = 1796144400000.0   # 2026-12-01T17:00:00Z in epoch ms


def _vapi_messages():
    """Real Vapi artifact.messages shape (system prompt, bot/user turns, tool call + result)."""
    return [
        {"role": "system", "message": "You are Elliot... SECRET PROMPT", "time": START_MS, "secondsFromStart": 0},
        {"role": "bot", "message": "Hi, this is Elliot from Rausch PT.", "time": START_MS + 1200,
         "endTime": START_MS + 3000, "secondsFromStart": 1.234, "duration": 1800},
        {"role": "user", "message": "  Hi, yes.  ", "time": START_MS + 4000, "secondsFromStart": 4.0},
        {"role": "tool_calls", "toolCalls": [{"id": "t1", "function": {"name": "check_availability"}}],
         "time": START_MS + 5000, "secondsFromStart": 5},
        {"role": "tool_call_result", "name": "check_availability", "result": "Tuesday 9 AM", "secondsFromStart": 6},
        {"role": "function", "message": "internal", "secondsFromStart": 6.5},
        {"role": "user", "message": "   ", "secondsFromStart": 7},
        {"role": "user", "message": "Yes.", "secondsFromStart": 8},
        {"role": "user", "message": "Yes.", "secondsFromStart": 8.4},   # barge-in duplicate: kept
        {"role": "assistant", "message": "Booked! ¿Algo más? 🙂 مرحبا", "secondsFromStart": 9.96},
    ]


# ─── T1: artifact.messages (end-of-call report) ──────────────────────────────

def test_t1_report_artifact_messages_mapped_and_filtered():
    report = {"type": "end-of-call-report", "startedAt": STARTED, "artifact": {"messages": _vapi_messages()}}
    out = extract_transcript(report)
    assert out == [
        {"role": "agent", "text": "Hi, this is Elliot from Rausch PT.", "t": 1.2},
        {"role": "patient", "text": "Hi, yes.", "t": 4.0},
        {"role": "patient", "text": "Yes.", "t": 8.0},
        {"role": "patient", "text": "Yes.", "t": 8.4},
        {"role": "agent", "text": "Booked! ¿Algo más? 🙂 مرحبا", "t": 10.0},
    ]
    assert "SECRET PROMPT" not in json.dumps(out)   # never the system prompt
    json.dumps(out)                                 # jsonb-serialisable


def test_t1_artifact_messages_win_over_text_transcript():
    report = {"artifact": {"messages": _vapi_messages(), "transcript": "AI: other\nUser: other"}}
    assert extract_transcript(report)[0]["text"].startswith("Hi, this is Elliot")


# ─── T2: older / other shapes ────────────────────────────────────────────────

def test_t2_top_level_messages_and_call_messages():
    msgs = [{"role": "bot", "message": "Hello", "secondsFromStart": 0.04}]
    assert extract_transcript({"messages": msgs}) == [{"role": "agent", "text": "Hello", "t": 0.0}]
    assert extract_transcript({"call": {"messages": msgs}}) == [{"role": "agent", "text": "Hello", "t": 0.0}]
    assert extract_transcript({"call": {"artifact": {"messages": msgs}}})[0]["role"] == "agent"


def test_t2_get_call_body_time_fallback():
    """GET /call/{id}: no secondsFromStart -> (time ms - startedAt) / 1000; neither -> t None."""
    body = {"id": "x", "startedAt": STARTED, "endedAt": ENDED, "artifact": {"messages": [
        {"role": "bot", "message": "Hi", "time": START_MS + 2560},
        {"role": "user", "message": "Hey"},
        {"role": "user", "message": "Before start?", "time": START_MS - 5000},
    ]}}
    assert extract_transcript(body) == [
        {"role": "agent", "text": "Hi", "t": 2.6},
        {"role": "patient", "text": "Hey", "t": None},
        {"role": "patient", "text": "Before start?", "t": None},
    ]


def test_t2_openai_content_field():
    msgs = [{"role": "assistant", "content": "Hi there"}, {"role": "user", "content": "Hello"},
            {"role": "tool", "content": "{...}"}]
    assert [m["role"] for m in extract_transcript({"messages": msgs})] == ["agent", "patient"]


def test_t2_text_transcript_fallback():
    text = ("Intro line with no speaker\n"
            "AI: Hi, this is Elliot.\n"
            "User: I want to book\n"
            "an evaluation please\n"
            "\n"
            "AI:   \n"
            "bot: Sure.\n"
            "Customer: Thanks")
    out = extract_transcript({"artifact": {"transcript": text}})
    assert out == [
        {"role": "agent", "text": "Hi, this is Elliot.", "t": None},
        {"role": "patient", "text": "I want to book an evaluation please", "t": None},
        {"role": "agent", "text": "Sure.", "t": None},
        {"role": "patient", "text": "Thanks", "t": None},
    ]
    assert extract_transcript({"transcript": "User: hi"}) == [{"role": "patient", "text": "hi", "t": None}]


# ─── T3: caps + bad input ────────────────────────────────────────────────────

def test_t3_caps_messages_and_text():
    msgs = [{"role": "user" if i % 2 else "bot", "message": f"line {i}", "secondsFromStart": i} for i in range(900)]
    out = extract_transcript({"artifact": {"messages": msgs}})
    assert len(out) == MAX_MESSAGES
    assert out[-1] == {"role": "agent", "text": TRUNCATED_MARKER, "t": None}
    assert out[-2]["text"] == f"line {MAX_MESSAGES - 2}"

    out = extract_transcript({"messages": [{"role": "user", "message": "x" * (MAX_TEXT + 500)}]})
    assert len(out) == 1 and len(out[0]["text"]) == MAX_TEXT


def test_t3_exactly_max_messages_has_no_marker():
    msgs = [{"role": "bot", "message": f"m{i}"} for i in range(MAX_MESSAGES)]
    out = extract_transcript({"messages": msgs})
    assert len(out) == MAX_MESSAGES and out[-1]["text"] == f"m{MAX_MESSAGES - 1}"
    assert TRUNCATED_MARKER not in [m["text"] for m in out]
    out = extract_transcript({"messages": msgs + [{"role": "user", "message": "extra"}]})
    assert len(out) == MAX_MESSAGES and out[-1]["text"] == TRUNCATED_MARKER
    assert out[-2]["text"] == f"m{MAX_MESSAGES - 2}"


def test_t3_nul_and_lone_surrogates_removed():
    out = extract_transcript({"artifact": {"messages": [
        {"role": "user", "message": "my\x00 DOB\x00", "secondsFromStart": 1},
        {"role": "bot", "message": "\x00\x00", "secondsFromStart": 2},          # only NULs -> dropped
        {"role": "bot", "message": "ok \ud800 fine", "secondsFromStart": 3},
    ]}})
    assert out == [{"role": "patient", "text": "my DOB", "t": 1.0}, {"role": "agent", "text": "ok  fine", "t": 3.0}]
    json.dumps(out).encode("utf-8")
    out = extract_transcript({"transcript": "AI: hi\x00 there\nUser\x00: yes\n\x00\nmore\x00"})
    assert out == [{"role": "agent", "text": "hi there", "t": None}, {"role": "patient", "text": "yes more", "t": None}]
    assert "\\u0000" not in json.dumps(out)


def test_t3_total_size_budget():
    msgs = [{"role": "bot", "message": "y" * MAX_TEXT} for _ in range(100)]
    out = extract_transcript({"messages": msgs})
    assert out[-1]["text"] == TRUNCATED_MARKER
    assert sum(len(m["text"]) for m in out) <= MAX_TOTAL_CHARS + len(TRUNCATED_MARKER)
    assert len(json.dumps(out).encode()) < 200_000


@pytest.mark.parametrize("src", [
    None, "text", 5, [], {}, {"artifact": None}, {"artifact": "x"}, {"artifact": {"messages": "nope"}},
    {"artifact": {"messages": [None, 1, "s", {"role": None}, {"role": "user", "message": 5},
                               {"role": "system", "message": "prompt"}]}},
    {"messages": [{"role": "user", "message": "", "secondsFromStart": 1}]},
    {"transcript": 123}, {"transcript": "no speaker lines at all"},
    {"type": "end-of-call-report", "endedReason": "customer-did-not-answer", "call": {"id": "c"}},
])
def test_t3_nothing_to_save_is_none(src):
    assert extract_transcript(src) is None


def test_t3_bad_times_never_raise():
    msgs = [{"role": "user", "message": "a", "secondsFromStart": float("nan")},
            {"role": "user", "message": "b", "secondsFromStart": float("inf")},
            {"role": "user", "message": "c", "secondsFromStart": True, "time": "soon"},
            {"role": "user", "message": "d", "secondsFromStart": -3}]
    out = extract_transcript({"startedAt": "garbage", "messages": msgs})
    assert [m["t"] for m in out] == [None, None, None, None]


# ─── T4: call times ──────────────────────────────────────────────────────────

def test_t4_call_times_same_math_as_webhook():
    assert extract_call_times({"startedAt": STARTED, "endedAt": ENDED}) == (STARTED, ENDED, 185)
    # webhook order: message.startedAt, else call.startedAt
    assert extract_call_times({"call": {"startedAt": STARTED, "endedAt": ENDED}}) == (STARTED, ENDED, 185)
    assert extract_call_times({"startedAt": STARTED, "call": {"startedAt": "2020-01-01T00:00:00Z",
                                                               "endedAt": ENDED}})[2] == 185


@pytest.mark.parametrize("src,expected", [
    ({}, (None, None, None)),
    (None, (None, None, None)),
    ({"startedAt": STARTED}, (STARTED, None, None)),
    ({"startedAt": "not a date", "endedAt": ENDED}, (None, ENDED, None)),
    ({"startedAt": 5, "endedAt": ENDED}, (None, ENDED, None)),
    ({"call": "x"}, (None, None, None)),
])
def test_t4_call_times_bad_input(src, expected):
    assert extract_call_times(src) == expected
