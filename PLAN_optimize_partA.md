# PLAN — Part A: audit, optimize, fix bugs (2026-12-06)

Goal: faster live-call endpoints, no unnecessary DB/Tebra calls, one clean DB access layer (ready for Postgres on AWS = Part B), approved bug fixes, industry-level readable code. LOCAL ONLY — no deploy, no SSH, no git push/commit, never print .env/secrets/patient names.

## HARD RULES (do not change behaviour)
Booking two-step confirm (CONFIRM FIRST → confirmed=true), idempotency windows, 12-hour late-change rule, owner checks, reschedule = create new BEFORE delete old, SMS held until end of call (webhook flush + 2-min safety net), every reply string the agents read (`CONFIRM FIRST`, `BOOKED`, `TAKEN`, `ALREADY MOVED`, `LATE CHANGE`, `RESCHEDULED`, `CANCELLED`, `NOT FOUND`, `[ids …]` tags, lookup text). 1 uvicorn worker. Unanswered-call retry logic (webhook `_not_reached` → in_progress up to 3) unchanged.

## USER-APPROVED BUG FIXES
1. Security: backend must use a server-only key (`SUPABASE_SERVICE_ROLE_KEY` if set, else current key) — never the browser anon key; write (do NOT apply) `migrations/rls_enable.sql` enabling RLS on all public tables. Applying it is a separate user step.
2. **Failed call START** (trigger_vapi_call returns None) → lead goes to `manual_follow_up` with note `[call_start_failed] <reason>` — NOT back to new/message_sent (user rule: a failed call or text never re-queues). Failed intro text already → manual_follow_up (keep).
3. Lead claim race: claim only if `queue_status` is still the value we read (conditional PATCH / `UPDATE … WHERE queue_status=$prev RETURNING id`); 0 rows → skip this round. Add `queue_status` to the scheduler selects.
4. Tebra throttle: every GetAppointments (incl. by-patient) goes through the throttle; sync job backs off on 429/IsError. (Cross-process lock comes with Postgres in Part B.)
6. Logs: no full Vapi bodies / raw SOAP XML / patient names / full phones in logs (IDs, lengths, last-4 only); `RotatingFileHandler` (10 MB × 5); docker logging max-size 10m.
7. Lead metadata merge atomic (no read-modify-write lost update).
8. Dashboard: paging past 1000 rows, explicit columns, real visit duration (45/60), date window on big tables.
9. Prune `_BOOKING_LOCKS` / `_APPT_LOCKS`; document 1-worker rule.
10. Pin `requirements.txt` versions (match what's installed/working).
11. timezone-aware UTC (`datetime.now(timezone.utc)`) instead of `utcnow()`.
NOT approved: bug 5 (lead-form spam) — skip. Bug 12 (dashboard auth refresh) → Part B.
NOT approved: answering the caller before the old visit is deleted on reschedule.

## PERFORMANCE (no behaviour change)
- Shared `httpx.AsyncClient`s (Supabase, Tebra, Twilio, Vapi) with keep-alive, created in FastAPI lifespan / scheduler startup; no per-call clients (~60 sites).
- `inbound-caller-lookup`: run the 2 Supabase queries with `asyncio.gather`.
- v2 inbound lookup / v1 lookup: kill N+1 — batch `in.(ids)` queries, parallel per-patient GetAppointments (still through the throttle).
- v2 create confirmed: parallel live check + read-only GetPatients; post-booking writes (cache, appointments, lead) in parallel. Optional read-only GetPatients prefetch on CONFIRM FIRST (cache 10 min by name+phone).
- v2 check-availability: `fetch_lead` ‖ `load_reference`; reference cache TTL 60 s → 10 min.
- reschedule/cancel: parallel old-visit reads where independent.
- Schedulers: one combined query per run; leads-sms poll 10 s → 60 s (configurable); `tebra_sync_log` retention (keep 14 days).
- Per-step ms timing logs on hot paths.

## SPLIT (no file overlap)
- **E2 data layer + schedulers + infra:** new `app/db/` (typed async repo functions; backend switch `DB_BACKEND=rest|pg`, default `rest` = today's Supabase REST; `pg` = asyncpg on `DATABASE_URL`), `app/services/supabase_service.py`, `calendar_store.py`, `faq_service.py`, `appointment_sms_service.py` (DB parts), `app/core/*` EXCEPT `app/core/http.py`, `app/main.py`, root `main.py` (delete + Dockerfile COPY), all `scheduler_*.py`, `requirements.txt`, `Dockerfile`, `docker-compose.yml`, `migrations/`. Bugs 1, 2, 3, 6, 7, 10, 11 + scheduler perf. FIRST deliverable: `app/db/INTERFACE.md` listing every function signature (E1 waits for it).
- **E1 API + services hot paths:** `app/api/*.py`, `app/core/http.py` (shared clients — create FIRST, E2 uses it), `app/services/tebra_service.py`, `booking_v2_service.py`, `twilio_service.py`, `app/utils/*`. Replace inline Supabase httpx in api files with `app/db` functions. Bugs 4, 9 (+ log hygiene in its files). Perf items above. Same-message tests + call-count tests (`tests/test_hot_path_calls.py`, httpx MockTransport with fake latency Supabase 80 ms / Tebra 800 ms) with before/after table.
- **E3 dashboard:** `frontend/rudraksh_rausch_form/**` only (do NOT touch `Rausch_Form`; mirrored after review). `lib/crm.ts` explicit columns + paging + date window + real duration; refresh 20 s → 60 s when visible; all DB access behind `lib/db.ts` (Part B swaps only this file). No auth changes, no spam fix. `npm run lint && npm run build`; same output JSON keys/counts; payload size before/after.

Tests: `uv run --python 3.11 --with-requirements requirements.txt --with pytest python -m pytest tests -q` must stay green (165 before). Tebra in tests = mocks only (user chose mocks + dry-run; no real Tebra writes).
