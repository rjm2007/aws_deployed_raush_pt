"""ops/db/backfill_transcripts.py: guards, Vapi GET handling, idempotent fill, counts-only output.
The DB helpers are replaced by an in-memory store and Vapi by an httpx.MockTransport (no network)."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import uuid
from pathlib import Path

import httpx
import pytest

from app.db import _pg, call_logs, inbound_calls

_RealAsyncClient = httpx.AsyncClient     # captured before conftest blocks real clients

_SPEC = importlib.util.spec_from_file_location(
    "backfill_transcripts", Path(__file__).resolve().parents[1] / "ops" / "db" / "backfill_transcripts.py")
bf = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = bf          # dataclasses look the module up while the class is built
_SPEC.loader.exec_module(bf)

LOCAL_URL = "postgresql://u:p@127.0.0.1:55432/rausch"
PROD_URL = "postgresql://u:p@postgres:5432/rausch"


def vid(n: int) -> str:
    return str(uuid.UUID(int=n))


def vapi_call(with_messages: bool = True) -> dict:
    body = {"id": "x", "startedAt": "2026-12-01T18:00:00.000Z", "endedAt": "2026-12-01T18:02:05.000Z"}
    if with_messages:
        body["artifact"] = {"messages": [
            {"role": "system", "message": "PROMPT", "secondsFromStart": 0},
            {"role": "bot", "message": "Hi, this is Elliot.", "secondsFromStart": 0.4},
            {"role": "user", "message": "Hi.", "secondsFromStart": 2.31},
            {"role": "tool_calls", "toolCalls": []},
        ]}
    return body


class Store:
    """In-memory stand-in for <table>.fetch_missing_transcripts / fill_transcript."""

    def __init__(self, rows: list[dict]):
        # rows are given newest first; created_at defaults to that order (helper orders created_at desc)
        self.rows = {r["id"]: dict(r, transcript=None, created_at=r.get("created_at") or f"2026-11-{30 - i:02d}")
                     for i, r in enumerate(rows)}
        self.writes: list[tuple[str, dict]] = []
        self.queries: list[tuple[int, str | None, tuple[str, str] | None]] = []

    async def fetch_missing_transcripts(self, limit: int, since_iso: str | None = None,
                                        before: tuple[str, str] | None = None) -> list[dict]:
        """Same contract as the db helper: created_at desc, id desc, rows strictly after `before`."""
        self.queries.append((limit, since_iso, before))
        rows = [r for r in self.rows.values()
                if r["transcript"] is None and (since_iso is None or r["created_at"] >= since_iso)
                and (before is None or (r["created_at"], r["id"]) < before)]
        rows.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
        return [{k: v for k, v in r.items() if k != "transcript"} for r in rows[:limit]]

    async def fill_transcript(self, row_id: str, data: dict) -> bool:
        row = self.rows.get(row_id)
        if row is None or row["transcript"] is not None:
            return False
        self.writes.append((row_id, data))
        row.update(data)
        return True


class Vapi:
    """MockTransport handler: per call id, a list of responses served in order (last one repeats)."""

    def __init__(self, plan: dict[str, list[httpx.Response]]):
        self.plan, self.hits = plan, []

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "api.vapi.ai"
        call_id = request.url.path.rsplit("/", 1)[-1]
        self.hits.append(call_id)
        queue = self.plan[call_id]
        return queue.pop(0) if len(queue) > 1 else queue[0]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("DB_BACKEND", "pg")
    monkeypatch.setenv("DATABASE_URL", LOCAL_URL)
    monkeypatch.setenv("VAPI_API_KEY", "test-key")
    from app.core import config
    monkeypatch.setattr(config, "VAPI_API_KEY", "test-key")

    async def no_close():
        return None
    monkeypatch.setattr(_pg, "close", no_close)


def install(monkeypatch, vapi: Vapi, stores: dict[str, Store]) -> None:
    transport = httpx.MockTransport(vapi.handle)

    class _MockClient(_RealAsyncClient):
        def __init__(self, *a, **kw):
            kw["transport"] = transport
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", _MockClient)
    for name, module in (("call_logs", call_logs), ("inbound_calls", inbound_calls)):
        store = stores.get(name, Store([]))
        monkeypatch.setattr(module, "fetch_missing_transcripts", store.fetch_missing_transcripts)
        monkeypatch.setattr(module, "fill_transcript", store.fill_transcript)


def sleeper(log: list[float]):
    async def sleep(seconds: float) -> None:
        log.append(seconds)
    return sleep


def run(argv: list[str], sleeps: list[float]) -> int:
    return asyncio.run(bf.run(bf.parse_args(argv), sleep=sleeper(sleeps)))


# ─── Guards ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("environ, dry_run, allow_prod, refused", [
    ({}, True, False, True),                                                  # nothing set
    ({"DB_BACKEND": "rest", "DATABASE_URL": LOCAL_URL}, True, False, True),   # REST never allowed
    ({"DB_BACKEND": "pg"}, True, False, True),                                # no URL
    ({"DB_BACKEND": "pg", "DATABASE_URL": "not a url"}, True, False, True),
    ({"DB_BACKEND": "pg", "DATABASE_URL": PROD_URL}, False, False, True),     # prod write without the flag
    ({"DB_BACKEND": "pg", "DATABASE_URL": PROD_URL}, True, False, False),     # prod dry-run is read-only
    ({"DB_BACKEND": "pg", "DATABASE_URL": PROD_URL}, False, True, False),
    ({"DB_BACKEND": "PG", "DATABASE_URL": LOCAL_URL}, False, False, False),
])
def test_env_guard(environ, dry_run, allow_prod, refused):
    problem = bf.env_problem(environ, dry_run, allow_prod)
    assert (problem is not None) is refused
    if problem:
        assert "u:p@" not in problem


def test_main_refuses_before_any_network_call(monkeypatch, capsys):
    monkeypatch.delenv("DB_BACKEND", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    def boom(*a, **kw):
        raise AssertionError("no client may be built")
    monkeypatch.setattr(httpx, "AsyncClient", boom)
    assert bf.main(["--dry-run"]) == 2
    out = capsys.readouterr()
    assert out.out == "" and "refusing" in out.err


def test_bad_flags_rejected():
    for argv in (["--limit", "0"], ["--rate", "0"], ["--table", "leads"]):
        with pytest.raises(SystemExit):
            bf.parse_args(argv)


# ─── Backfill ────────────────────────────────────────────────────────────────

def test_fill_counts_idempotent_and_counts_only_output(env, monkeypatch, capsys):
    logs = Store([
        {"id": "row-ok", "vapi_call_id": vid(1), "duration_seconds": 125, "started_at": None, "ended_at": None},
        {"id": "row-404", "vapi_call_id": vid(2), "duration_seconds": None, "started_at": None, "ended_at": None},
        {"id": "row-empty", "vapi_call_id": vid(3), "duration_seconds": None, "started_at": None, "ended_at": None},
        {"id": "row-500", "vapi_call_id": vid(4), "duration_seconds": None, "started_at": None, "ended_at": None},
    ])
    inbound = Store([
        {"id": "in-test", "call_id": "test-call-17", "duration_seconds": None, "started_at": None, "ended_at": None},
        {"id": "in-ok", "call_id": vid(5).upper(), "duration_seconds": None,
         "started_at": "2026-12-01T17:59:59+00:00", "ended_at": None},
    ])
    vapi = Vapi({
        vid(1): [httpx.Response(200, json=vapi_call())],
        vid(2): [httpx.Response(404, json={"message": "not found"})],
        vid(3): [httpx.Response(200, json=vapi_call(with_messages=False))],
        vid(4): [httpx.Response(503)],
        vid(5).upper(): [httpx.Response(200, json=vapi_call())],
    })
    install(monkeypatch, vapi, {"call_logs": logs, "inbound_calls": inbound})
    sleeps: list[float] = []

    assert run(["--rate", "1000"], sleeps) == 0
    out = capsys.readouterr().out
    assert out.splitlines() == [
        "call_logs: scanned=4 eligible=4 filled=1 no_transcript=1 not_found=1 skipped_non_vapi_id=0 errors=1",
        "inbound_calls: scanned=2 eligible=1 filled=1 no_transcript=0 not_found=0 skipped_non_vapi_id=1 errors=0",
        "done",
    ]
    assert "Hi" not in out and vid(1) not in out and "row-ok" not in out

    (row_id, data), = logs.writes
    assert row_id == "row-ok"
    assert data["transcript"] == [{"role": "agent", "text": "Hi, this is Elliot.", "t": 0.4},
                                  {"role": "patient", "text": "Hi.", "t": 2.3}]
    # times only where the row had NULL: duration_seconds was already 125
    assert data["started_at"] == "2026-12-01T18:00:00.000Z" and data["ended_at"] == "2026-12-01T18:02:05.000Z"
    assert "duration_seconds" not in data
    (_, in_data), = inbound.writes
    assert set(in_data) == {"transcript", "ended_at", "duration_seconds"} and in_data["duration_seconds"] == 125
    assert "test-call-17" not in vapi.hits      # non-Vapi ids never reach Vapi

    # second run: nothing new is filled, no row is written twice
    assert run(["--rate", "1000"], sleeps) == 0
    out2 = capsys.readouterr().out.splitlines()
    assert "filled=0" in out2[0] and "filled=0" in out2[1]
    assert len(logs.writes) == 1 and len(inbound.writes) == 1


def test_dry_run_writes_nothing(env, monkeypatch, capsys):
    logs = Store([{"id": "r1", "vapi_call_id": vid(1), "duration_seconds": None, "started_at": None, "ended_at": None}])
    install(monkeypatch, Vapi({vid(1): [httpx.Response(200, json=vapi_call())]}), {"call_logs": logs})
    assert run(["--dry-run", "--table", "call_logs"], []) == 0
    assert capsys.readouterr().out.splitlines() == [
        "call_logs: scanned=1 eligible=1 would_fill=1 no_transcript=0 not_found=0 skipped_non_vapi_id=0 errors=0", "done"]
    assert logs.writes == []


def test_429_honours_retry_after_then_gives_up(env, monkeypatch, capsys):
    logs = Store([
        {"id": "r1", "vapi_call_id": vid(1), "duration_seconds": None, "started_at": None, "ended_at": None},
        {"id": "r2", "vapi_call_id": vid(2), "duration_seconds": None, "started_at": None, "ended_at": None},
    ])
    vapi = Vapi({
        vid(1): [httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200, json=vapi_call())],
        vid(2): [httpx.Response(429, headers={"Retry-After": "999"})],
    })
    install(monkeypatch, vapi, {"call_logs": logs})
    sleeps: list[float] = []
    assert run(["--table", "call_logs", "--rate", "1000"], sleeps) == 0
    assert capsys.readouterr().out.splitlines()[0] == (
        "call_logs: scanned=2 eligible=2 filled=1 no_transcript=0 not_found=0 skipped_non_vapi_id=0 errors=1")
    assert vapi.hits.count(vid(1)) == 2 and vapi.hits.count(vid(2)) == bf.MAX_TRIES
    assert 7.0 in sleeps and bf.MAX_RETRY_AFTER_SECONDS in sleeps     # long waits are capped


def test_limit_is_page_size_and_table_selection(env, monkeypatch, capsys):
    logs = Store([{"id": f"r{n}", "vapi_call_id": vid(n), "duration_seconds": None, "started_at": None, "ended_at": None}
                  for n in range(1, 6)])
    inbound = Store([{"id": "in1", "call_id": vid(9), "duration_seconds": None, "started_at": None, "ended_at": None}])
    vapi = Vapi({vid(n): [httpx.Response(200, json=vapi_call())] for n in range(1, 6)})
    install(monkeypatch, vapi, {"call_logs": logs, "inbound_calls": inbound})
    assert run(["--table", "call_logs", "--limit", "2", "--rate", "1000"], []) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == ["call_logs: scanned=5 eligible=5 filled=5 no_transcript=0 not_found=0 skipped_non_vapi_id=0 errors=0",
                     "done"]
    assert sorted(vapi.hits) == sorted(vid(n) for n in range(1, 6))     # each call read exactly once
    assert inbound.queries == []                                          # other table untouched
    # keyset paging: fixed page size, each page starts after the previous page's last (created_at, id)
    assert [q[0] for q in logs.queries] == [2, 2, 2]
    assert [q[2] for q in logs.queries] == [None, ("2026-11-29", "r2"), ("2026-11-27", "r4")]


def test_unfillable_newest_rows_do_not_block_older_rows(env, monkeypatch, capsys):
    """More than --limit newest rows can never be filled; paging must still reach the older ones."""
    dead = [{"id": f"dead{n}", "vapi_call_id": vid(n), "duration_seconds": None, "started_at": None, "ended_at": None}
            for n in range(1, 6)]                                                     # newest: 404 / no transcript
    tests = [{"id": f"test{n}", "vapi_call_id": f"test-call-{n}", "duration_seconds": None,
              "started_at": None, "ended_at": None} for n in range(3)]               # non-Vapi ids
    old = [{"id": f"old{n}", "vapi_call_id": vid(100 + n), "duration_seconds": None, "started_at": None,
            "ended_at": None} for n in range(3)]                                     # oldest: fillable
    logs = Store(dead + tests + old)
    plan = {vid(n): [httpx.Response(404 if n % 2 else 200, json=vapi_call(with_messages=False))] for n in range(1, 6)}
    plan.update({vid(100 + n): [httpx.Response(200, json=vapi_call())] for n in range(3)})
    vapi = Vapi(plan)
    install(monkeypatch, vapi, {"call_logs": logs})

    assert run(["--table", "call_logs", "--limit", "2", "--rate", "1000"], []) == 0
    assert capsys.readouterr().out.splitlines()[0] == (
        "call_logs: scanned=11 eligible=8 filled=3 no_transcript=2 not_found=3 skipped_non_vapi_id=3 errors=0")
    assert sorted(r for r, _ in logs.writes) == ["old0", "old1", "old2"]
    assert len(vapi.hits) == 8                       # no Vapi call repeated across pages

    # second run: reads the dead rows once more, fills nothing, still terminates
    vapi.hits.clear()
    assert run(["--table", "call_logs", "--limit", "2", "--rate", "1000"], []) == 0
    assert "scanned=8 eligible=5 filled=0" in capsys.readouterr().out
    assert len(logs.writes) == 3


def test_dry_run_pages_past_would_fill_rows(env, monkeypatch, capsys):
    """In dry-run nothing is written, so filled rows stay candidates; paging must still end."""
    logs = Store([{"id": f"r{n}", "vapi_call_id": vid(n), "duration_seconds": None, "started_at": None, "ended_at": None}
                  for n in range(1, 6)])
    install(monkeypatch, Vapi({vid(n): [httpx.Response(200, json=vapi_call())] for n in range(1, 6)}), {"call_logs": logs})
    assert run(["--dry-run", "--table", "call_logs", "--limit", "2", "--rate", "1000"], []) == 0
    assert "scanned=5 eligible=5 would_fill=5" in capsys.readouterr().out
    assert logs.writes == []


def test_since_is_passed_to_the_db_helper(env, monkeypatch, capsys):
    logs = Store([
        {"id": "new", "vapi_call_id": vid(1), "created_at": "2026-11-20T00:00:00+00:00",
         "duration_seconds": None, "started_at": None, "ended_at": None},
        {"id": "older", "vapi_call_id": vid(2), "created_at": "2026-10-01T00:00:00+00:00",
         "duration_seconds": None, "started_at": None, "ended_at": None},
    ])
    vapi = Vapi({vid(1): [httpx.Response(200, json=vapi_call())]})
    install(monkeypatch, vapi, {"call_logs": logs})
    assert run(["--table", "call_logs", "--since", "2026-11-01", "--rate", "1000"], []) == 0
    assert "scanned=1 eligible=1 filled=1" in capsys.readouterr().out
    assert {q[1] for q in logs.queries} == {"2026-11-01T00:00:00+00:00"}
    assert vapi.hits == [vid(1)]


@pytest.mark.parametrize("value, expected", [
    ("2026-11-01", "2026-11-01T00:00:00+00:00"),
    ("2026-11-01T08:30:00Z", "2026-11-01T08:30:00+00:00"),
    ("2026-11-01T08:30:00-08:00", "2026-11-01T08:30:00-08:00"),
])
def test_since_parsing(value, expected):
    assert bf.parse_args(["--since", value]).since == expected


def test_bad_since_rejected():
    with pytest.raises(SystemExit):
        bf.parse_args(["--since", "last week"])


def test_rate_limiter_spaces_requests():
    now = [0.0]
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    limiter = bf.RateLimiter(4, sleep, clock=lambda: now[0])

    async def go():
        for _ in range(3):
            await limiter.wait()
    asyncio.run(go())
    assert waits == [0.25, 0.25]


def test_network_error_is_counted_not_fatal(env, monkeypatch, capsys):
    logs = Store([{"id": "r1", "vapi_call_id": vid(1), "duration_seconds": None, "started_at": None, "ended_at": None}])

    class Down(Vapi):
        def handle(self, request):
            raise httpx.ConnectTimeout("timeout", request=request)
    install(monkeypatch, Down({}), {"call_logs": logs})
    assert run(["--table", "call_logs"], []) == 0
    assert "errors=1" in capsys.readouterr().out
