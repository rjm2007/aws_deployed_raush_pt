"""Clinic names in texts and tool args -> the leads.preferred_location value (location_enum).

Kris test (Dec 2026): a texter named Laguna Niguel but the placeholder lead showed "Not assigned".
`clinic_of(text)`  -> one clinic named in a text (common typos ok), None when none or two different ones.
`pick_location(...)` -> the clinic to save: newest texts first, then tool args, then older texts.
Pure functions (unit-tested); pipeline.remember_location writes it (only into an EMPTY preferred_location).
"""

from __future__ import annotations

import re

# location_enum values (migrations/000_baseline_schema.sql)
LAGUNA_NIGUEL = "Laguna Niguel"
DANA_POINT = "Dana Point"
MISSION_VIEJO = "Mission Viejo"
FORT_FITNESS = "Fort Fitness - Laguna Hills"

# two-word names: (canonical spelling without space, clinic, max typo distance)
_PAIRS = (("lagunaniguel", LAGUNA_NIGUEL, 2), ("danapoint", DANA_POINT, 2), ("missionviejo", MISSION_VIEJO, 2),
          ("lagunahills", FORT_FITNESS, 1), ("fortfitness", FORT_FITNESS, 2))
# one-word names that alone mean the clinic (never "dana" / "laguna" / "mission": names and other clinics)
_SINGLE = (("niguel", LAGUNA_NIGUEL, 1), ("viejo", MISSION_VIEJO, 1))
_NOT_SINGLE = {"nigel"}           # a first name on its own ("Laguna Nigel" is still caught as a pair)
_SHORT = {"danapt": DANA_POINT, "danapointe": DANA_POINT}
_WORD = re.compile(r"[a-z]+")


def _dist(a: str, b: str, cap: int) -> int:
    """Levenshtein distance, stops early above cap (returns cap + 1)."""
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        if min(cur) > cap:
            return cap + 1
        prev = cur
    return prev[-1]


def clinics_in(text) -> set[str]:
    """Every clinic named in the text (typos like 'laguna nigel', 'mission veijo', 'dana pt')."""
    words = _WORD.findall(str(text or "").lower())
    found: set[str] = set()
    for i, w in enumerate(words):
        nxt = words[i + 1] if i + 1 < len(words) else ""
        for joined in (w, w + nxt):
            if joined in _SHORT:
                found.add(_SHORT[joined])
            for canon, clinic, cap in _PAIRS:
                if len(joined) >= len(canon) - cap and _dist(joined, canon, cap) <= cap:
                    # the pair must really be two parts of the name (not one long unrelated word)
                    found.add(clinic)
        for canon, clinic, cap in _SINGLE:
            if len(w) >= 5 and w not in _NOT_SINGLE and _dist(w, canon, cap) <= cap:
                found.add(clinic)
    return found


def clinic_of(text) -> str | None:
    """The ONE clinic a text names, else None (none, or two different clinics = not sure)."""
    found = clinics_in(text)
    return next(iter(found)) if len(found) == 1 else None


def pick_location(new_texts: list[str], tool_locations: list[str], older_texts: list[str]) -> str | None:
    """new_texts / older_texts newest first; tool_locations in call order (the last call wins)."""
    for t in new_texts:
        c = clinic_of(t)
        if c:
            return c
    for loc in reversed(tool_locations):
        c = clinic_of(loc)
        if c:
            return c
    for t in older_texts:
        c = clinic_of(t)
        if c:
            return c
    return None
