"""One in-process debounce worker (single uvicorn worker), restart-safe.

- The webhook calls schedule(phone, due_utc) after storing a text (in-memory dict phone -> due).
- The loop wakes at the next due time (max 30 s), and every 30 s + at startup merges sms_threads.fetch_due(now)
  (restart recovery and the 08:00 quiet-hours release). Each merge also runs the optional `on_poll` hook
  (pipeline.run_worker sets it to the stuck-'sending' sweep), so a crash mid-send is caught within ~30 s + 2 min.
- At most MAX_PARALLEL threads are processed at once; one phone is never processed twice in parallel
  (a phone due while it runs stays queued until that run ends).
The work per phone is pipeline.process_thread (it re-reads the DB, so a stale due time is harmless).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Awaitable, Callable

from app.core.logger import logger
from app.utils.log_safe import mask_phone

MAX_PARALLEL = 3
POLL_SECONDS = 30.0


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(v) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


class Debouncer:
    def __init__(self, process: Callable[[str], Awaitable] | None = None, *,
                 clock: Callable[[], datetime] = _utc_now, max_parallel: int = MAX_PARALLEL,
                 poll_seconds: float = POLL_SECONDS, fetch_due: Callable[[str], Awaitable[list]] | None = None,
                 on_poll: Callable[[], Awaitable] | None = None):
        self.process = process
        self.clock = clock
        self.max_parallel = max_parallel
        self.poll_seconds = poll_seconds
        self._fetch_due = fetch_due
        self.on_poll = on_poll
        self.due: dict[str, datetime] = {}
        self.running: dict[str, asyncio.Task] = {}
        self._wake: asyncio.Event | None = None
        self._stop = False
        self._last_merge: datetime | None = None

    # ── called by the webhook / pipeline ──
    def schedule(self, phone: str, due) -> None:
        d = _parse(due) or self.clock()
        self.due[phone] = d          # newest due wins (debounce reset); the pipeline re-checks the DB anyway
        if self._wake is not None:
            self._wake.set()

    async def merge_db(self) -> int:
        fetch = self._fetch_due
        if fetch is None:
            from app.db import sms_threads
            fetch = sms_threads.fetch_due
        now = self.clock()
        self._last_merge = now
        if self.on_poll is not None:
            try:
                await self.on_poll()
            except Exception as e:
                logger.warning("[sms] debounce poll hook failed: %s", type(e).__name__)
        try:
            rows = await fetch(now.isoformat())
        except Exception as e:
            logger.warning("[sms] debounce fetch_due failed: %s", type(e).__name__)
            return 0
        n = 0
        for r in rows or []:
            p = r.get("phone")
            if p and p not in self.due and p not in self.running:
                self.due[p] = _parse(r.get("pending_reply_at")) or now
                n += 1
        return n

    def _start(self, phone: str) -> asyncio.Task:
        async def go():
            try:
                if self.process is not None:
                    await self.process(phone)
            except Exception as e:   # pipeline never raises; belt and braces
                logger.error("[sms] debounce process failed phone=%s: %s", mask_phone(phone), type(e).__name__)
            finally:
                self.running.pop(phone, None)
                if self._wake is not None:
                    self._wake.set()
        t = asyncio.create_task(go())
        self.running[phone] = t
        return t

    async def run_due(self, now: datetime | None = None) -> list[str]:
        """Start every due phone (respecting MAX_PARALLEL and one-run-per-phone). Returns the phones started."""
        now = now or self.clock()
        started = []
        for phone, d in sorted(self.due.items(), key=lambda kv: kv[1]):
            if len(self.running) >= self.max_parallel:
                break
            if d > now or phone in self.running:
                continue
            self.due.pop(phone, None)
            self._start(phone)
            started.append(phone)
        return started

    def next_wait(self, now: datetime | None = None) -> float:
        now = now or self.clock()
        waiting = [d for p, d in self.due.items() if p not in self.running]
        w = self.poll_seconds
        if waiting and len(self.running) < self.max_parallel:
            w = min(w, max(0.0, (min(waiting) - now).total_seconds()))
        if self._last_merge is not None:
            w = min(w, max(0.0, self.poll_seconds - (now - self._last_merge).total_seconds()))
        return w

    async def loop(self) -> None:
        self._wake = asyncio.Event()
        self._stop = False
        await self.merge_db()
        while not self._stop:
            try:
                now = self.clock()
                if self._last_merge is None or (now - self._last_merge).total_seconds() >= self.poll_seconds:
                    await self.merge_db()
                await self.run_due(now)
                wait = self.next_wait()
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=max(wait, 0.05))
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("[sms] debounce loop error: %s", type(e).__name__)
                await asyncio.sleep(1.0)

    async def stop(self, wait_seconds: float = 5.0) -> None:
        self._stop = True
        if self._wake is not None:
            self._wake.set()
        tasks = list(self.running.values())
        if tasks:
            await asyncio.wait(tasks, timeout=wait_seconds)


_DEBOUNCER = Debouncer()


def get() -> Debouncer:
    return _DEBOUNCER


def schedule(phone: str, due) -> None:
    _DEBOUNCER.schedule(phone, due)
