"""
Fill call_logs.transcript / inbound_calls.transcript (migration 009) for calls logged before the
webhook saved transcripts. Reads each call from Vapi with GET /call/{id} only (never writes to Vapi)
and stores the same normalised list the webhook stores (app/services/call_transcript.py).

Safe to re-run: only rows whose transcript is still NULL are read, and every write is guarded by
`transcript IS NULL`, so a second run fills 0. started_at / ended_at / duration_seconds are added
only where the row has them NULL. Prints counts only (no ids, names or transcript text).

Fails closed: DB_BACKEND=pg and DATABASE_URL must be set in the shell environment (the .env file
is not trusted for this, it would fall back to Supabase REST). Writing to a non-local database
also needs --i-know-this-is-prod; --dry-run never writes.

Usage (from the backend folder):
  DB_BACKEND=pg DATABASE_URL=postgresql://... python ops/db/backfill_transcripts.py --dry-run
  ... [--limit 200] [--since 2026-11-01] [--table call_logs|inbound_calls|both] [--rate 4]
      [--i-know-this-is-prod]
--limit is the page size: rows that can never be filled (no transcript, deleted call, test id) do not
block older rows, the run reads every candidate once (newest first) and stops.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx

BACKEND_ROOT = Path(__file__).resolve().parents[2]
VAPI_BASE_URL = "https://api.vapi.ai"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
MAX_TRIES = 3                  # per call, only 429 is retried
MAX_RETRY_AFTER_SECONDS = 30.0
HTTP_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
TIME_COLUMNS = ("started_at", "ended_at", "duration_seconds")

Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class TableSpec:
    name: str
    vapi_id_column: str        # column holding the Vapi call id


TABLES = {
    "call_logs": TableSpec("call_logs", "vapi_call_id"),
    "inbound_calls": TableSpec("inbound_calls", "call_id"),
}


@dataclass
class Counts:
    scanned: int = 0
    eligible: int = 0
    filled: int = 0
    no_transcript: int = 0
    not_found: int = 0
    skipped_non_vapi_id: int = 0
    errors: int = 0

    def line(self, table: str, dry_run: bool) -> str:
        parts = []
        for f in fields(self):
            label = "would_fill" if (f.name == "filled" and dry_run) else f.name
            parts.append(f"{label}={getattr(self, f.name)}")
        return f"{table}: " + " ".join(parts)


# ─── Guards ──────────────────────────────────────────────────────────────────

def env_problem(env: Mapping[str, str], dry_run: bool, allow_prod: bool) -> str | None:
    """Why the run must stop before any network call, or None. Never echoes the URL."""
    if (env.get("DB_BACKEND") or "").strip().lower() != "pg":
        return "set DB_BACKEND=pg explicitly (refusing to fall back to Supabase REST)"
    url = (env.get("DATABASE_URL") or "").strip()
    if not url:
        return "set DATABASE_URL explicitly"
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return "DATABASE_URL is not a valid URL"
    if not host:
        return "DATABASE_URL has no host"
    if not dry_run and host not in LOCAL_HOSTS and not allow_prod:
        return "DATABASE_URL is not a local database: add --i-know-this-is-prod to write, or use --dry-run"
    return None


def parse_since(value: str) -> str:
    """argparse type for --since: an ISO date or datetime (naive = UTC), returned as ISO text."""
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        raise argparse.ArgumentTypeError("use an ISO date or time, e.g. 2026-11-01 or 2026-11-01T08:00:00Z") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.isoformat()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Backfill call transcripts from Vapi (GET only).")
    ap.add_argument("--dry-run", action="store_true", help="read Vapi and count, write nothing")
    ap.add_argument("--limit", type=int, default=200,
                    help="rows read per DB page (default 200); the run pages until every candidate is read")
    ap.add_argument("--since", type=parse_since, default=None,
                    help="only calls created at/after this ISO date or time, e.g. 2026-11-01")
    ap.add_argument("--table", choices=("call_logs", "inbound_calls", "both"), default="both")
    ap.add_argument("--rate", type=float, default=4.0, help="max Vapi requests per second (default 4)")
    ap.add_argument("--i-know-this-is-prod", dest="allow_prod", action="store_true",
                    help="allow writes to a non-local DATABASE_URL")
    args = ap.parse_args(argv)
    if args.limit < 1:
        ap.error("--limit must be >= 1")
    if args.rate <= 0:
        ap.error("--rate must be > 0")
    return args


# ─── Vapi (GET only) ─────────────────────────────────────────────────────────

class RateLimiter:
    """At most `rate` calls per second (evenly spaced)."""

    def __init__(self, rate: float, sleep: Sleep = asyncio.sleep, clock: Callable[[], float] = time.monotonic):
        self.interval, self.sleep, self.clock = 1.0 / rate, sleep, clock
        self.next_at = 0.0

    async def wait(self) -> None:
        now = self.clock()
        if now < self.next_at:
            await self.sleep(self.next_at - now)
            now = self.next_at
        self.next_at = now + self.interval


def retry_after_seconds(response: httpx.Response, attempt: int) -> float:
    try:
        wait = float(response.headers.get("Retry-After", ""))
    except ValueError:
        wait = 2.0 ** attempt
    return min(max(wait, 0.0), MAX_RETRY_AFTER_SECONDS)


async def fetch_vapi_call(client: httpx.AsyncClient, call_id: str, limiter: RateLimiter,
                          sleep: Sleep = asyncio.sleep) -> tuple[str, dict | None]:
    """('ok', body) | ('not_found', None) | ('error', None). 429 honours Retry-After, max MAX_TRIES tries."""
    for attempt in range(1, MAX_TRIES + 1):
        await limiter.wait()
        try:
            r = await client.get(f"/call/{call_id}")
        except httpx.HTTPError:
            return "error", None
        if r.status_code == 200:
            try:
                body = r.json()
            except ValueError:
                return "error", None
            return ("ok", body) if isinstance(body, dict) else ("error", None)
        if r.status_code == 404:
            return "not_found", None
        if r.status_code == 429 and attempt < MAX_TRIES:
            await sleep(retry_after_seconds(r, attempt))
            continue
        return "error", None
    return "error", None


# ─── Backfill ────────────────────────────────────────────────────────────────

def fill_data(row: dict, call: dict) -> dict | None:
    """Columns to write for one row from a Vapi call body, or None when the call has no transcript."""
    from app.services.call_transcript import extract_call_times, extract_transcript

    transcript = extract_transcript(call)
    if not transcript:
        return None
    data: dict = {"transcript": transcript}
    for column, value in zip(TIME_COLUMNS, extract_call_times(call)):
        if value and row.get(column) is None:
            data[column] = value
    return data


def table_module(spec: TableSpec):
    from app.db import call_logs, inbound_calls
    return {"call_logs": call_logs, "inbound_calls": inbound_calls}[spec.name]


async def candidate_pages(db, page_size: int, since_iso: str | None):
    """Yield pages of candidate rows, newest first, walking the (created_at, id) keyset cursor.

    Rows that can never be filled (no transcript, 404, non-Vapi ids) keep `transcript IS NULL`, so an
    offset-free cursor is what lets the scan move past them. The seen-id guard ends the scan if a page
    ever repeats a row (e.g. a row without created_at, or a dry run where nothing is written)."""
    seen: set[str] = set()
    before: tuple[str, str] | None = None
    while True:
        rows = await db.fetch_missing_transcripts(page_size, since_iso, before=before)
        page = [r for r in rows if r.get("id") not in seen]
        seen.update(r.get("id") for r in page)
        if page:
            yield page
        last = rows[-1] if rows else None
        if len(rows) < page_size or not page or not last.get("created_at"):
            return
        before = (str(last["created_at"]), str(last["id"]))


async def backfill_table(spec: TableSpec, client: httpx.AsyncClient, limiter: RateLimiter, *,
                         page_size: int, since_iso: str | None, dry_run: bool,
                         sleep: Sleep = asyncio.sleep) -> Counts:
    db = table_module(spec)
    counts = Counts()
    async for rows in candidate_pages(db, page_size, since_iso):
        counts.scanned += len(rows)
        for row in rows:
            await backfill_row(spec, db, row, client, limiter, counts, dry_run=dry_run, sleep=sleep)
    return counts


async def backfill_row(spec: TableSpec, db, row: dict, client: httpx.AsyncClient, limiter: RateLimiter,
                       counts: Counts, *, dry_run: bool, sleep: Sleep) -> None:
    vapi_id = str(row.get(spec.vapi_id_column) or "").strip()
    if not UUID_RE.match(vapi_id):
        counts.skipped_non_vapi_id += 1
        return
    counts.eligible += 1
    status, call = await fetch_vapi_call(client, vapi_id, limiter, sleep)
    if status == "not_found":
        counts.not_found += 1
        return
    if status != "ok":
        counts.errors += 1
        return
    try:
        data = fill_data(row, call)
    except Exception:      # extractor contract is "never raises"; a surprise must not stop the run
        counts.errors += 1
        return
    if data is None:
        counts.no_transcript += 1
    elif dry_run or await db.fill_transcript(row["id"], data):
        counts.filled += 1
    else:
        counts.errors += 1


async def run(args: argparse.Namespace, sleep: Sleep = asyncio.sleep) -> int:
    sys.path.insert(0, str(BACKEND_ROOT))
    from app.core.config import VAPI_API_KEY
    from app.db import core

    if core.backend_name() != "pg":
        print("refusing: DB backend is not pg", file=sys.stderr)
        return 2
    if not VAPI_API_KEY:
        print("refusing: VAPI_API_KEY is not set", file=sys.stderr)
        return 2
    specs = list(TABLES.values()) if args.table == "both" else [TABLES[args.table]]
    limiter = RateLimiter(args.rate, sleep)
    try:
        async with httpx.AsyncClient(base_url=VAPI_BASE_URL, timeout=HTTP_TIMEOUT,
                                     headers={"Authorization": f"Bearer {VAPI_API_KEY}"}) as client:
            for spec in specs:
                counts = await backfill_table(spec, client, limiter, page_size=args.limit, since_iso=args.since,
                                              dry_run=args.dry_run, sleep=sleep)
                print(counts.line(spec.name, args.dry_run), flush=True)
    finally:
        from app.db import _pg
        await _pg.close()
    print("done")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # Checked before app.core.config runs load_dotenv(): the target DB must come from the shell.
    problem = env_problem(os.environ, args.dry_run, args.allow_prod)
    if problem:
        print(f"refusing: {problem}", file=sys.stderr)
        return 2
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
