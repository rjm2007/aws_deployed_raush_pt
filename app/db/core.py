"""
Generic query layer under every app/db repository function.

One small filter language, two backends:
  - rest (default): Supabase PostgREST through the shared keep-alive client app.core.http.get_client("supabase").
    Filters compile to the same PostgREST params the old code sent (eq./in./or=(...) ...).
  - pg: asyncpg pool on DATABASE_URL (Part B, AWS Postgres). Filters compile to SQL with $n params;
    rows are converted to the REST JSON shapes (uuid/date/time/timestamp -> str) so callers see no difference.

Every function here RAISES DBError on failure. Repository modules decide whether to swallow it
(old services returned None/False) or let it through (calendar_store).

STATS counts DB round trips (one HTTP request or one SQL statement) — used by tests / perf reports.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Iterable, Sequence
from uuid import UUID

from app.core.config import SUPABASE_HEADERS, SUPABASE_URL

DEFAULT_TIMEOUT = 10.0
PAGE = 1000            # PostgREST caps one select at 1000 rows

STATS = {"round_trips": 0}


def reset_stats() -> None:
    STATS["round_trips"] = 0


def backend_name() -> str:
    b = (os.getenv("DB_BACKEND") or "rest").strip().lower()
    return "pg" if b in ("pg", "postgres", "postgresql") else "rest"


class DBError(Exception):
    """A failed DB call. str() is log-safe (status + error code + short message, never row values)."""

    def __init__(self, op: str, table: str, status: int | None = None, code: str | None = None,
                 message: str = "", body: str = ""):
        self.op, self.table, self.status, self.code = op, table, status, code
        self.message = (message or "")[:200]
        self.body = body or ""          # full error text, for classification only — do not log
        super().__init__(f"{op} {table} status={status} code={code} msg={self.message}")


# ─── Filters ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class F:
    col: str
    op: str            # eq neq lt lte gt gte in is_null not_null is_true
    value: Any = None


@dataclass(frozen=True)
class Or:
    items: tuple


@dataclass(frozen=True)
class And:
    items: tuple


def eq(col, v):  return F(col, "eq", v)
def neq(col, v): return F(col, "neq", v)
def lt(col, v):  return F(col, "lt", v)
def lte(col, v): return F(col, "lte", v)
def gt(col, v):  return F(col, "gt", v)
def gte(col, v): return F(col, "gte", v)
def in_(col, values: Iterable): return F(col, "in", tuple(values))
def is_null(col):  return F(col, "is_null")
def not_null(col): return F(col, "not_null")
def is_true(col):  return F(col, "is_true")
def or_(*items):   return Or(tuple(items))
def and_(*items):  return And(tuple(items))


# ─── REST compilation ────────────────────────────────────────────────────────

_PLAIN = re.compile(r"^[A-Za-z0-9_\-.]+$")


def _rest_val(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, (date, time)):
        return v.isoformat()
    return str(v)


def _in_item(v) -> str:
    s = _rest_val(v)
    return s if _PLAIN.match(s) else '"' + s.replace('"', '\\"') + '"'


def _rest_atom(f: F, nested: bool) -> str:
    """'eq.x' (top level, value raw) — nested in or/and, values with reserved chars are quoted."""
    if f.op == "in":
        return "in.(" + ",".join(_in_item(v) for v in f.value) + ")"
    if f.op == "is_null":
        return "is.null"
    if f.op == "not_null":
        return "not.is.null"
    if f.op == "is_true":
        return "is.true"
    s = _rest_val(f.value)
    if nested and re.search(r'[,()"]', s):
        s = '"' + s.replace('"', '\\"') + '"'
    return f"{f.op}.{s}"


def _rest_nested(node) -> str:
    if isinstance(node, F):
        return f"{node.col}.{_rest_atom(node, True)}"
    inner = ",".join(_rest_nested(x) for x in node.items)
    return ("or(" if isinstance(node, Or) else "and(") + inner + ")"


def rest_params(filters: Sequence = (), columns: str | None = None, order: str | None = None,
                limit: int | None = None, offset: int | None = None) -> list[tuple[str, str]]:
    params: list[tuple[str, str]] = []
    if columns is not None:
        params.append(("select", columns))
    for node in filters:
        if isinstance(node, F):
            params.append((node.col, _rest_atom(node, False)))
        elif isinstance(node, Or):
            params.append(("or", "(" + ",".join(_rest_nested(x) for x in node.items) + ")"))
        else:   # top-level And == plain filters
            params.extend(rest_params(node.items))
    if order:
        params.append(("order", order))
    if limit is not None:
        params.append(("limit", str(int(limit))))
    if offset is not None:
        params.append(("offset", str(int(offset))))
    return params


def _headers(prefer: str | None) -> dict:
    h = dict(SUPABASE_HEADERS)
    if prefer:
        h["Prefer"] = prefer
    else:
        h.pop("Prefer", None)
    return h


def _err_from(r, op: str, table: str) -> DBError:
    code = msg = None
    try:
        j = r.json()
        if isinstance(j, dict):
            code, msg = j.get("code"), j.get("message")
    except Exception:
        pass
    return DBError(op, table, r.status_code, code, msg or "", r.text or "")


async def _rest(method: str, path: str, *, op: str, table: str, params=None, json_body=None,
                prefer: str | None = None, ok=(200, 201, 204), timeout: float = DEFAULT_TIMEOUT):
    from app.core.http import get_client
    import httpx
    STATS["round_trips"] += 1
    try:
        r = await get_client("supabase").request(method, f"{SUPABASE_URL}/rest/v1/{path}", params=params or [],
                                                 json=json_body, headers=_headers(prefer), timeout=timeout)
    except httpx.HTTPError as e:
        raise DBError(op, table, None, "network", type(e).__name__) from e
    if r.status_code not in ok:
        raise _err_from(r, op, table)
    return r


def _rows(r) -> list[dict]:
    if r.status_code == 204 or not r.content:
        return []
    data = r.json()
    return data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])


# ─── PG compilation ──────────────────────────────────────────────────────────

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _qi(name: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"bad identifier {name!r}")
    return f'"{name}"'


def _pg_text(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (dict, list)):
        return json.dumps(v)
    if isinstance(v, (datetime, date, time)):
        return v.isoformat()
    return str(v)


class _Sql:
    def __init__(self, types: dict[str, str]):
        self.types, self.args = types, []

    def param(self, col: str, v) -> str:
        self.args.append(_pg_text(v))
        return f"${len(self.args)}::text::{self.types.get(col, 'text')}"

    def where(self, node) -> str:
        if isinstance(node, (Or, And)):
            parts = [self.where(x) for x in node.items]
            joiner = " OR " if isinstance(node, Or) else " AND "
            return "(" + joiner.join(parts) + ")" if parts else "TRUE"
        c = _qi(node.col)
        if node.op == "is_null":
            return f"{c} IS NULL"
        if node.op == "not_null":
            return f"{c} IS NOT NULL"
        if node.op == "is_true":
            return f"{c} IS TRUE"
        if node.op == "in":
            self.args.append([_pg_text(v) for v in node.value])
            return f"{c} = ANY(${len(self.args)}::text[]::{self.types.get(node.col, 'text')}[])"
        sym = {"eq": "=", "neq": "<>", "lt": "<", "lte": "<=", "gt": ">", "gte": ">="}[node.op]
        return f"{c} {sym} {self.param(node.col, node.value)}"

    def where_all(self, filters) -> str:
        return " AND ".join(self.where(f) for f in filters) if filters else "TRUE"


def _pg_cols(columns: str | None) -> str:
    if not columns or columns.strip() == "*":
        return "*"
    return ", ".join(_qi(c.strip()) for c in columns.split(",") if c.strip())


def _pg_order(order: str | None) -> str:
    if not order:
        return ""
    parts = []
    for item in order.split(","):
        bits = item.strip().split(".")
        d = bits[1].upper() if len(bits) > 1 and bits[1].lower() in ("asc", "desc") else "ASC"
        parts.append(f"{_qi(bits[0])} {d}")
    return " ORDER BY " + ", ".join(parts)


def _iso_rest(v) -> str:
    """isoformat like PostgREST/Postgres JSON: fractional seconds without trailing zeros
    (…:09.86753+00:00, not …:09.867530+00:00); no fraction when microsecond == 0 (same as isoformat)."""
    s = v.isoformat()
    if isinstance(v, date) and not isinstance(v, datetime):
        return s
    if v.microsecond:
        frac = f".{v.microsecond:06d}"
        s = s.replace(frac, frac.rstrip("0"), 1)
    return s


def _plain(v):
    if isinstance(v, UUID):
        return str(v)
    if isinstance(v, (datetime, date, time)):
        return _iso_rest(v)
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    return v


def _pg_rows(records) -> list[dict]:
    return [{k: _plain(v) for k, v in dict(r).items()} for r in records]


# ─── Public API ──────────────────────────────────────────────────────────────

async def select(table: str, filters: Sequence = (), columns: str = "*", order: str | None = None,
                 limit: int | None = None, offset: int | None = None,
                 timeout: float = DEFAULT_TIMEOUT) -> list[dict]:
    if backend_name() == "pg":
        from app.db import _pg
        types = await _pg.column_types(table)
        q = _Sql(types)
        sql = f"SELECT {_pg_cols(columns)} FROM {_qi(table)} WHERE {q.where_all(filters)}{_pg_order(order)}"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        if offset:
            sql += f" OFFSET {int(offset)}"
        return _pg_rows(await _pg.fetch(sql, q.args, op="select", table=table))
    r = await _rest("GET", table, op="select", table=table, ok=(200, 206), timeout=timeout,
                    params=rest_params(filters, columns, order, limit, offset), prefer="return=representation")
    return _rows(r)


async def select_all(table: str, filters: Sequence = (), columns: str = "*", order: str | None = None,
                     timeout: float = DEFAULT_TIMEOUT) -> list[dict]:
    """Every matching row (REST pages past the 1000-row cap; pg is one query)."""
    if backend_name() == "pg":
        return await select(table, filters, columns, order)
    out: list[dict] = []
    offset = 0
    while True:
        rows = await select(table, filters, columns, order, limit=PAGE, offset=offset, timeout=timeout)
        out.extend(rows)
        if len(rows) < PAGE:
            return out
        offset += PAGE


async def insert(table: str, rows: dict | list[dict], returning: bool = True, on_conflict: str | None = None,
                 timeout: float = DEFAULT_TIMEOUT) -> list[dict]:
    """INSERT one row (dict) or many (list). on_conflict=col -> upsert (merge duplicates)."""
    many = isinstance(rows, list)
    if backend_name() == "pg":
        from app.db import _pg
        items = rows if many else [rows]
        if not items:
            return []
        types = await _pg.column_types(table)
        cols = list(dict.fromkeys(k for it in items for k in it))
        q = _Sql(types)
        values = ", ".join("(" + ", ".join(q.param(c, it.get(c)) if c in it else "DEFAULT" for c in cols) + ")"
                           for it in items)
        sql = f"INSERT INTO {_qi(table)} ({', '.join(_qi(c) for c in cols)}) VALUES {values}"
        if on_conflict:
            upd = [c for c in cols if c != on_conflict]
            sql += f" ON CONFLICT ({_qi(on_conflict)}) " + (
                "DO UPDATE SET " + ", ".join(f"{_qi(c)} = EXCLUDED.{_qi(c)}" for c in upd) if upd else "DO NOTHING")
        if returning:
            sql += " RETURNING *"
            return _pg_rows(await _pg.fetch(sql, q.args, op="insert", table=table))
        await _pg.execute(sql, q.args, op="insert", table=table)
        return []
    prefer = ("resolution=merge-duplicates," if on_conflict else "") + (
        "return=representation" if returning else "return=minimal")
    params = [("on_conflict", on_conflict)] if on_conflict else []
    r = await _rest("POST", table, op="insert", table=table, params=params, json_body=rows, prefer=prefer,
                    timeout=timeout)
    return _rows(r) if returning else []


async def update(table: str, filters: Sequence, data: dict, returning: bool = True,
                 timeout: float = DEFAULT_TIMEOUT) -> list[dict]:
    """UPDATE rows matching filters. Returns the updated rows (empty list = nothing matched, when returning)."""
    if not filters:
        raise ValueError("update without filters")
    if backend_name() == "pg":
        from app.db import _pg
        types = await _pg.column_types(table)
        q = _Sql(types)
        sets = ", ".join(f"{_qi(k)} = {q.param(k, v)}" for k, v in data.items())
        sql = f"UPDATE {_qi(table)} SET {sets} WHERE {q.where_all(filters)}"
        if returning:
            return _pg_rows(await _pg.fetch(sql + " RETURNING *", q.args, op="update", table=table))
        await _pg.execute(sql, q.args, op="update", table=table)
        return []
    r = await _rest("PATCH", table, op="update", table=table, params=rest_params(filters), json_body=data,
                    prefer="return=representation" if returning else "return=minimal", timeout=timeout)
    return _rows(r) if returning else []


async def delete(table: str, filters: Sequence, returning: str | None = None,
                 timeout: float = DEFAULT_TIMEOUT) -> list[dict]:
    """DELETE rows matching filters. returning='col1,col2' -> those columns of the deleted rows."""
    if not filters:
        raise ValueError("delete without filters")
    if backend_name() == "pg":
        from app.db import _pg
        types = await _pg.column_types(table)
        q = _Sql(types)
        sql = f"DELETE FROM {_qi(table)} WHERE {q.where_all(filters)}"
        if returning:
            return _pg_rows(await _pg.fetch(sql + f" RETURNING {_pg_cols(returning)}", q.args,
                                            op="delete", table=table))
        await _pg.execute(sql, q.args, op="delete", table=table)
        return []
    params = rest_params(filters)
    if returning:
        params.append(("select", returning))
    r = await _rest("DELETE", table, op="delete", table=table, params=params, timeout=timeout,
                    prefer="return=representation" if returning else "return=minimal")
    return _rows(r) if returning else []


async def rpc(name: str, args: dict, timeout: float = DEFAULT_TIMEOUT):
    """Call a Postgres function. REST: POST /rest/v1/rpc/<name>. pg: SELECT name(args...) by named params."""
    if backend_name() == "pg":
        from app.db import _pg
        names = list(args)
        sql = f"SELECT {_qi(name)}(" + ", ".join(f"{_qi(n)} => ${i + 1}" for i, n in enumerate(names)) + ")"
        return await _pg.fetchval(sql, [args[n] for n in names], op="rpc", table=name)
    r = await _rest("POST", f"rpc/{name}", op="rpc", table=name, json_body=args, ok=(200, 204),
                    prefer="return=representation", timeout=timeout)
    return r.json() if r.content else None
