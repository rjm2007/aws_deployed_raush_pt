"""Carrier keywords handled in code before the AI (exact whole message only, after normalize)."""

from __future__ import annotations

import re
import unicodedata

STOP_WORDS = {"STOP", "STOPALL", "STOP ALL", "UNSUBSCRIBE", "CANCEL", "CANCEL ALL", "END", "QUIT", "REVOKE",
              "OPTOUT", "OPT OUT", "OPT-OUT"}
START_WORDS = {"START", "UNSTOP"}
HELP_WORDS = {"HELP", "INFO"}

# zero-width / invisible marks some phones and keyboards add (ZWSP, ZWNJ, ZWJ, LRM/RLM, word joiner, BOM, VS16)
_INVISIBLE = re.compile(r"[​-‏⁠-⁤﻿︎️]")
# anything that is not a letter/digit at either end: punctuation, quotes, emoji, symbols, spaces
_EDGES = re.compile(r"^[\W_]+|[\W_]+$")


def normalize(body: str | None) -> str:
    """NFKC (fullwidth 'ＳＴＯＰ' -> 'STOP'), drop invisible marks, trim emoji/quotes/punctuation at both ends,
    collapse spaces, uppercase. 'Stop!!! 😡' -> 'STOP', '"STOP"' -> 'STOP', 'opt-out' -> 'OPT-OUT'."""
    s = unicodedata.normalize("NFKC", body or "")
    s = _INVISIBLE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = _EDGES.sub("", s)
    return s.upper()


def classify(body: str | None, opted_out: bool = False) -> str | None:
    """'stop' | 'start' | 'help' | None. 'YES' counts as start only when the number is opted out.
    'stop texting me', 'cancel my appt', 'end of day works' are NOT keywords (they go to the agent).
    START from a number that never opted out is still 'start' (handled in code, but no reply is sent)."""
    s = normalize(body)
    if s in STOP_WORDS:
        return "stop"
    if s in START_WORDS or (opted_out and s == "YES"):
        return "start"
    if s in HELP_WORDS:
        return "help"
    return None


def is_bare_cancel(body: str | None) -> bool:
    """A single 'CANCEL' may mean 'cancel my visit' -> opt-out AND a staff call."""
    return normalize(body) == "CANCEL"
