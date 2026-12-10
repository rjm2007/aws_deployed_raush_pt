"""Test helpers for the SMS agent tests (not a test module).

FakeCore: an in-memory stand-in for app.db.core.select/insert/update/delete that understands the real filter
objects (eq, in_, or_, ...), so app/db/sms.py, app/db/sms_threads.py and the pipeline run unchanged on top.
- `twilio_sid` is unique on sms_conversations (DBError 23505, like migration 011).
- `missing_cols` / `missing_tables` simulate a DB without migration 011.
FakeClock: shared fake time for created_at and the pipeline.
"""

from __future__ import annotations

import asyncio
import itertools
import types
import uuid
from datetime import datetime, timedelta, timezone

from app.db import core
from app.db.core import And, DBError, F, Or


class FakeClock:
    def __init__(self, start: datetime):
        self.t = start

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> datetime:
        self.t = self.t + timedelta(seconds=seconds)
        return self.t


def _ts(v):
    if isinstance(v, str) and len(v) >= 19 and v[4] == "-" and v[10] == "T":
        try:
            d = datetime.fromisoformat(v.replace("Z", "+00:00"))
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            return v
    return v


def _cmp(a, b):
    a, b = _ts(a), _ts(b)
    if isinstance(a, bool) or isinstance(b, bool):
        return a, b
    if isinstance(a, (int, float)) and isinstance(b, str):
        b = type(a)(b)
    if isinstance(b, (int, float)) and isinstance(a, str):
        a = type(b)(a)
    return a, b


def _match(row: dict, node) -> bool:
    if isinstance(node, Or):
        return any(_match(row, x) for x in node.items)
    if isinstance(node, And):
        return all(_match(row, x) for x in node.items)
    v = row.get(node.col)
    if node.op == "is_null":
        return v is None
    if node.op == "not_null":
        return v is not None
    if node.op == "is_true":
        return v is True
    if node.op == "in":
        return v is not None and str(v) in {str(x) for x in node.value}
    if v is None:
        return False
    a, b = _cmp(v, node.value)
    if node.op == "eq":
        return str(a) == str(b) if not isinstance(a, datetime) else a == b
    if node.op == "neq":
        return str(a) != str(b) if not isinstance(a, datetime) else a != b
    return {"lt": a < b, "lte": a <= b, "gt": a > b, "gte": a >= b}[node.op]


DEFAULTS = {
    "sms_conversations": {"status": "sent", "meta": None, "lead_id": None, "intent": None, "twilio_sid": None},
    "sms_threads": {"lead_id": None, "summary": None, "summary_upto": None, "opted_out": False, "opted_out_at": None,
                    "needs_staff": False, "needs_staff_reason": None, "needs_staff_at": None,
                    "last_inbound_at": None, "last_outbound_at": None, "pending_since": None,
                    "pending_reply_at": None, "pending_seq": 0, "held_reason": None, "processing_until": None,
                    "replied_upto": None},
    "leads": {"metadata": {}, "queue_status": "new"},
}
PKEY = {"sms_threads": "phone"}


class FakeCore:
    def __init__(self, clock: FakeClock):
        self.clock = clock
        self.tables: dict[str, list[dict]] = {}
        self.missing_cols: dict[str, set] = {}
        self.missing_tables: set[str] = set()
        self.fail: set[str] = set()          # tables whose every call raises (DB down)
        self.calls = 0
        self._seq = itertools.count(1)

    def install(self, monkeypatch):
        monkeypatch.setattr(core, "select", self.select)
        monkeypatch.setattr(core, "insert", self.insert)
        monkeypatch.setattr(core, "update", self.update)
        monkeypatch.setattr(core, "delete", self.delete)

        async def no_rpc(name, args, timeout=None):     # merge_lead_metadata not installed -> RMW fallback
            raise DBError("rpc", name, 404, "PGRST202", "not found")
        monkeypatch.setattr(core, "rpc", no_rpc)
        return self

    def rows(self, table: str) -> list[dict]:
        return self.tables.setdefault(table, [])

    def _check(self, op, table, data: dict | None = None):
        self.calls += 1
        if table in self.fail:
            raise DBError(op, table, 500, "XX000", "down")
        if table in self.missing_tables:
            raise DBError(op, table, None, "42P01", "relation does not exist")
        bad = set(data or {}) & self.missing_cols.get(table, set())
        if bad:
            raise DBError(op, table, None, "42703", f"column {sorted(bad)[0]} does not exist")

    async def select(self, table, filters=(), columns="*", order=None, limit=None, offset=None, timeout=None):
        cols = [c.strip() for c in (columns or "*").split(",")]
        self._check("select", table, {c: 1 for c in cols if c != "*"})
        await asyncio.sleep(0)
        out = [dict(r) for r in self.rows(table) if all(_match(r, f) for f in filters)]
        for item in reversed((order or "").split(",") if order else []):
            bits = item.strip().split(".")
            desc = len(bits) > 1 and bits[1] == "desc"
            out.sort(key=lambda r: (r.get(bits[0]) is None, _ts(r.get(bits[0])) or ""), reverse=desc)
        if offset:
            out = out[offset:]
        if limit is not None:
            out = out[:limit]
        return out

    def _new_row(self, table, data):
        row = dict(DEFAULTS.get(table, {}))
        row.update({"created_at": self.clock().isoformat()})
        if table not in PKEY:
            row["id"] = str(uuid.uuid4())
        row["_n"] = next(self._seq)
        # created_at strictly increasing even with a frozen clock (like real inserts a few µs apart)
        row["created_at"] = (self.clock() + timedelta(microseconds=row["_n"])).isoformat()
        row.update(data)
        return row

    async def insert(self, table, rows, returning=True, on_conflict=None, timeout=None):
        items = rows if isinstance(rows, list) else [rows]
        for it in items:
            self._check("insert", table, it)
        await asyncio.sleep(0)
        out = []
        for it in items:
            tbl = self.rows(table)
            if table == "sms_conversations" and it.get("twilio_sid") and \
                    "twilio_sid" not in self.missing_cols.get(table, set()) and \
                    "status" not in self.missing_cols.get(table, set()):
                if any(r.get("twilio_sid") == it["twilio_sid"] for r in tbl):
                    raise DBError("insert", table, 409, "23505", "duplicate key")
            if on_conflict:
                hit = next((r for r in tbl if r.get(on_conflict) == it.get(on_conflict)), None)
                if hit is not None:
                    hit.update(it)
                    out.append({k: v for k, v in hit.items() if k != "_n"})
                    continue
            row = self._new_row(table, it)
            tbl.append(row)
            out.append({k: v for k, v in row.items() if k != "_n"})
        return out if returning else []

    async def update(self, table, filters, data, returning=True, timeout=None):
        self._check("update", table, data)
        await asyncio.sleep(0)
        out = []
        for r in self.rows(table):
            if all(_match(r, f) for f in filters):
                r.update(data)
                out.append({k: v for k, v in r.items() if k != "_n"})
        return out if returning else []

    async def delete(self, table, filters, returning=None, timeout=None):
        self._check("delete", table)
        keep, gone = [], []
        for r in self.rows(table):
            (gone if all(_match(r, f) for f in filters) else keep).append(r)
        self.tables[table] = keep
        return gone if returning else []

    # helpers
    def outbound(self, phone=None):
        return [r for r in self.rows("sms_conversations") if r.get("direction") == "outbound"
                and (phone is None or r.get("phone_number") == phone)]

    def inbound(self, phone=None):
        return [r for r in self.rows("sms_conversations") if r.get("direction") == "inbound"
                and (phone is None or r.get("phone_number") == phone)]

    def thread(self, phone):
        return next((r for r in self.rows("sms_threads") if r["phone"] == phone), None)


def agent_result(reply="Hi, this is Elliot. How can I help?", *, no_reply=False, side_effects=False, tools=(),
                 needs_staff=None, error=None):
    return types.SimpleNamespace(reply=reply, no_reply=no_reply, side_effects=side_effects, tools=list(tools),
                                 needs_staff=needs_staff, error=error)


class FakeAgent:
    """Stand-in for app.sms_agent.agent (E2). `behavior(phone, msgs)` may be async; default = fixed reply."""

    def __init__(self, behavior=None):
        self.calls: list[tuple[str, list[dict]]] = []
        self.behavior = behavior

    async def run_agent(self, phone, new_msgs, *, rid, llm=None):
        self.calls.append((phone, [dict(m) for m in new_msgs]))
        if self.behavior is None:
            return agent_result()
        r = self.behavior(phone, new_msgs)
        if asyncio.iscoroutine(r):
            r = await r
        return r

    def module(self):
        m = types.ModuleType("app.sms_agent.agent")
        m.run_agent = self.run_agent
        m.AgentResult = agent_result
        return m
