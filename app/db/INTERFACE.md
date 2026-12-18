# app/db — data access interface (E2 → E1 contract)

One place for every database read/write. API code and services call these functions; nothing else
builds Supabase URLs. Backend switch: `DB_BACKEND=rest` (default, today's Supabase REST through
`app.core.http.get_client("supabase")`) or `DB_BACKEND=pg` (asyncpg pool on `DATABASE_URL`, Part B).

Both backends return the SAME shapes: rows are plain dicts, uuids/dates/times/timestamps as strings
(REST JSON style, e.g. `"2026-12-02"`, `"07:00:00"`, `"2026-12-02T15:00:00+00:00"`).

```python
from app.db import leads, appointments, inbound_calls, call_logs, callbacks, notifications, sms, calendar, faq
from app.db import DBError, init_db, close_db, backend_name
```

## Error rules (same as today's code)
- `leads / appointments / inbound_calls / call_logs / callbacks / notifications / sms / faq`: never raise.
  Reads return `None` / `[]` / `{}` on error, writes return `False` / `None` (and log status + error code, no PII).
- `calendar.*`: raises `calendar.CalendarStoreError` (subclass of `DBError`) on any error — exactly like
  `calendar_store` today. `app/services/calendar_store.py` stays as a re-export, so `calendar_store.X` keeps working.
- `rid` is only used in log lines.

## Lifecycle
| function | notes |
|---|---|
| `async init_db() -> None` | pg: open pool. rest: no-op. Call in FastAPI lifespan / scheduler start. |
| `async close_db() -> None` | pg: close pool. rest: no-op (http clients are closed by `close_clients()`). |
| `backend_name() -> str` | `"rest"` or `"pg"` |

## leads (`app.db.leads`)

`PLACEHOLDER_NAME_PREFIX = "Unknown texter ***"`: name prefix of the SMS agent's placeholder lead (`pipeline.placeholder_lead_row`). `OLD_PLACEHOLDER_NAME_PREFIXES = ("Text from ***",)` (name before Dec 10 2026); `PLACEHOLDER_NAME_PREFIXES` = both; `is_placeholder_name(name)`. The live voice `inbound-caller-lookup` and `context.is_placeholder` drop leads whose `full_name` starts with either (R09; name filter only, no new columns or HTTP calls).
Column constants: `COLS_V2` (`id,full_name,phone,service_of_interest,preferred_location,queue_status,lead_outcome,tebra_patient_id,metadata,notes`),
`COLS_STATUS` (`id,queue_status,lead_outcome,call_attempts,last_called_at`), `COLS_WEBHOOK` (`id,queue_status,lead_outcome,call_attempts,notes,metadata`),
`COLS_CALLER_LOOKUP` (`id,full_name,phone,service_of_interest,preferred_location,queue_status,tebra_patient_id,created_at,updated_at`).

| function | replaces |
|---|---|
| `async fetch_lead(lead_id, columns=COLS_V2, rid="?") -> dict \| None` | `booking_v2_service.fetch_lead`; leads.py update-lead-status GET (`columns=COLS_STATUS`); webhook GET (`columns=COLS_WEBHOOK`) |
| `async update_lead(lead_id, data, rid="?") -> bool` | `supabase_service.supabase_update_lead` (plain PATCH, body as given) |
| `async update_lead_with_metadata(lead_id, data, metadata_patch=None, rid="?") -> bool` | `booking_v2_service.update_lead` — same semantics (`updated_at` setdefault, metadata merged) but the merge is ATOMIC (bug 7: RPC `merge_lead_metadata`, fallback read-modify-write until the RPC exists) |
| `async find_leads_by_phones(phone_variants: list[str], limit=10, columns=COLS_CALLER_LOOKUP) -> list[dict]` | leads.py `_fetch_leads_by_phone` (same filter `phone=in.(…)`, order `updated_at.desc`). Optional `columns=` (SMS agent asks `id,metadata,updated_at` for opt-out / needs-staff checks) |
| `async fetch_call_candidates(batch_size: int, now_utc: datetime) -> dict[str, list[dict]]` | scheduler_leads 4 GETs, same filters, now run in parallel (asyncio.gather). Keys `new`, `in_progress`, `follow_up`, `message_sent`; rows include `queue_status` |
| `async claim_lead(lead_id, expected_status, data) -> bool` | conditional PATCH `id=eq.X&queue_status=eq.<expected>`; False = someone else changed it (bug 3) |
| `async fetch_new_leads(batch_size) -> list[dict]` | scheduler_leads_sms poll; `COLS_INTRO` includes `metadata` (intro skipped when `metadata.do_not_text`) |

## appointments (`app.db.appointments`)
Column constants: `COLS_V2_FETCH`, `COLS_V2_BY_TEBRA`, `COLS_V2_CHILD`, `COLS_V2_RECENT`, `COLS_SMS` (= appointment_sms `_APPT_SELECT`), `COLS_WEBHOOK_SMS`, `COLS_CALLER_LOOKUP`, `COLS_REMINDER_24`, `COLS_REMINDER_2`.

| function | replaces |
|---|---|
| `async insert_appointment(data) -> dict \| None` | `supabase_insert_appointment` |
| `async update_appointment(appt_id, data) -> bool` | `supabase_update_appointment` |
| `async fetch_appointment(appointment_id=None, tebra_appointment_id=None, rid="?") -> dict \| None` | `booking_v2_service.fetch_appointment` |
| `async fetch_appointment_by_tebra(tebra_appointment_id, rid="?") -> dict \| None` | `booking_v2_service.fetch_appointment_by_tebra` (newest by created_at) |
| `async fetch_rescheduled_child(old_appointment_id, rid="?") -> dict \| None` | `booking_v2_service.fetch_rescheduled_child` (status scheduled/confirmed) |
| `async fetch_v2_bookings_for_day(provider_id, date_yyyy_mm_dd, lead_id=None, phone_e164=None, rid="?") -> list[dict] \| None` | the GET inside `booking_v2_service.find_recent_booking` (keep the minute-window logic in the service). `None` = error, `[]` = none |
| `async fetch_by_id(appt_id, columns) -> dict \| None` | webhook GET `appointments?id=eq.`; appointments.py reschedule "old_sb_appt" GET (`columns="patient_name,patient_phone,service,location,lead_id"`) |
| `async fetch_by_ids(ids: list[str], columns=COLS_SMS) -> dict[str, dict]` | appointment_sms `_fetch_appointments` (`id=in.(…)`) |
| `async fetch_latest_child(old_appointment_id, columns) -> dict \| None` | webhook `rescheduled_from_id=eq.X&order=updated_at.desc&limit=1` (no status filter) |
| `async fetch_id_for_tebra(tebra_id) -> str \| None` | appointments.py `_supabase_appointment_id_for_tebra` |
| `async fetch_ids_for_tebra(tebra_ids: list[str]) -> dict[str, str]` | NEW batch version (kills the N+1 in `_attach_supabase_ids`): `{tebra_id: supabase_id}` |
| `async find_v1_booking_by_lead(lead_id, date, time_hhmm) -> dict \| None` | appointments.py STEP 1c lead idempotency (`status=eq.scheduled`, select `id,tebra_appointment_id`) |
| `async find_v1_booking_by_phone(phone_digits, date, time_hhmm, location) -> dict \| None` | STEP 1c inbound idempotency (select `id,tebra_appointment_id,patient_name`) |
| `async find_reschedule_child_at(old_appointment_id, date, time_hhmm) -> dict \| None` | v1 reschedule idempotency guard (select `id,tebra_appointment_id`) |
| `async fetch_upcoming_by_phones(phone_variants, today_yyyy_mm_dd, limit=10) -> list[dict]` | leads.py `_fetch_upcoming_appointments_by_phone` (practice_id or null filter kept) |
| `async fetch_practice_day(appointment_date) -> list[dict]` | GET inside `supabase_fetch_appointments_by_patient_date_time` (filtering stays in the service) |
| `async fetch_reminder_candidates(kind: "24hr"\|"2hr", date, batch_size) -> list[dict]` | scheduler_reminders GETs |
| `async set_reminder_flag(appt_id, kind, value: bool, updated_at: str) -> bool` | scheduler_reminders PATCHes |

## inbound_calls (`app.db.inbound_calls`)
| function | replaces |
|---|---|
| `async upsert_inbound_call(data) -> tuple[dict \| None, str \| None]` | `supabase_upsert_inbound_call` (error codes `missing_table` / `schema_mismatch` / `write_failed` unchanged) |
| `async fetch_by_call_id(call_id) -> dict \| None` | `supabase_fetch_inbound_call_by_call_id` |
| `async update_by_id(row_id, data) -> bool` | `supabase_update_inbound_call_by_id` |
| `async fetch_latest_complete_by_caller(caller_number) -> dict \| None` | `supabase_fetch_latest_inbound_by_caller_number` (caller digits already normalized by caller) |
| `async fetch_missing_transcripts(limit, since_iso=None, before=None) -> list[dict]` | NEW (009 backfill): one page of rows with `transcript is null`, cols `COLS_MISSING_TRANSCRIPT` (`id,call_id,duration_seconds,started_at,ended_at,created_at`), order `created_at desc, id desc`; `before=(created_at, id)` of the previous page's last row gives the next page; `[]` on error |
| `async fill_transcript(row_id, data) -> bool` | NEW (009 backfill): UPDATE `id=row_id AND transcript is null`; True only when exactly 1 row changed (idempotent). Note: the `updated_at` trigger bumps that column |

`upsert_inbound_call`: if the DB lacks the 009 column (`42703` / `PGRST204` / `42804`) and the payload has `transcript`
(`NEW_INBOUND_KEYS`), it retries once without it (warning log) — the row still saves. Same for `22P05` (transcript
text Postgres cannot store, e.g. a NUL char). Other errors: codes unchanged.

## call_logs / scheduled_callbacks
| function | replaces |
|---|---|
| `call_logs.insert_call_log(data, rid="?") -> dict \| None` | POST in `_insert_call_log` (mapping/outcome logic stays in supabase_service) |
| `call_logs.fetch_missing_transcripts(limit, since_iso=None, before=None) -> list[dict]` | NEW (009 backfill): one page, `transcript is null and vapi_call_id not null`, cols `id,vapi_call_id,duration_seconds,started_at,ended_at,created_at`, same order + `before` cursor as inbound; `[]` on error |
| `call_logs.fill_transcript(row_id, data) -> bool` | NEW (009 backfill): UPDATE `id=row_id AND transcript is null`; True only when exactly 1 row changed (idempotent) |
| `callbacks.insert_scheduled_callback(data) -> dict \| None` | `supabase_insert_scheduled_callback` |

`insert_call_log`: if the DB lacks the 009 columns (`42703` / `PGRST204` / `42804`) and the payload has any of
`NEW_CALL_LOG_KEYS` (`transcript, started_at, ended_at`), it retries once without them (warning log), so call logging
keeps working on a DB where `migrations/009_call_transcripts.sql` is not applied yet. On `22P05` (bad transcript
text) it retries once without `transcript` only (times kept). Rule: `call_logs.retry_drop_keys`.

Transcript jsonb shape (both tables, built by `app/services/call_transcript.py`):
`[{"role": "agent"|"patient", "text": str, "t": float|None}]` — `t` = seconds from call start; NULL = not saved.
Transcripts hold PHI: log line counts only, never the text.

## notification_log (`app.db.notifications`)
| function | replaces |
|---|---|
| `async insert(data) -> dict \| None` | `supabase_insert_notification_log`, scheduler inserts |
| `async sent_exists(appointment_id, notification_type) -> bool` | sms `_already_sent`; webhook dedupe GET |
| `async lead_ids_already_sent(lead_ids, notification_type) -> set[str] \| None` | NEW batch dedupe for intro SMS (`None` = error) |
| `async queued_exists(vapi_call_id, appointment_id, notification_type) -> bool` | `notify_appointment_sms` "already queued" GET |
| `async patch(row_id, data, only_status=None) -> list[dict]` | sms `_patch_log` |
| `async claim_pending_for_call(vapi_call_id) -> list[dict]` | sms `_claim_pending` (pending → processing, sorted by created_at) |
| `async fetch_pending_sms(limit=500) -> list[dict] \| None` | `flush_stale_pending` GET (`None` = error) |

## sms_conversations (`app.db.sms`)
Never raises. Phones are matched on all their stored formats (`phone_variants(phone)`). Message rows returned as
`id, role, direction, message, intent, created_at, lead_id, meta` (`meta` only after 011). `intent`: `None` = intro
text, `elliot` = agent reply, `elliot_auto` = fixed keyword / MMS / fallback / 911 reply (dashboard labels: Intro text / Elliot / Reply).
| function | notes |
|---|---|
| `async insert_message(row) -> bool` | unchanged: scheduler inserts into `sms_conversations` |
| `async insert_inbound(row) -> "new" \| "duplicate" \| "error"` | webhook store; `duplicate` = same `twilio_sid` already stored (unique index, 011) → webhook stops |
| `async insert_outbound(row) -> dict \| None` | outbox inserts the row FIRST with status `sending` (at-most-once send) |
| `async set_status(row_id, status, twilio_sid=None) -> bool` | `sent / recorded / failed / skipped` after the send |
| `async recent_messages(phone, limit=20) -> list[dict]` | oldest first (agent context) |
| `async inbound_after(phone, after_iso \| None) -> list[dict]` | unanswered inbound texts (after `sms_threads.replied_upto`) |
| `async count_inbound_since(phone, since_iso) -> int` | rate limit |
| `async recent_inbound_phones(phones, since_iso) -> set[str] \| None` | which of `phones` texted at/after since (returned as given, matched on last 10 digits). `None` = DB error. Reads `sms_conversations` only — works without 011. Used by `scheduler_leads.py` (call pause) and `scheduler_leads_sms.py` (skip intro); both treat `None` / missing function as "no pause" |
| `async link_phone_to_lead(phone, lead_id) -> int` | back-links this phone's rows with no lead (unknown texter → `save_contact`) |
| `async stale_sending(older_than_iso) -> list[dict]` | stuck-`sending` sweep → `failed` + ONE needs-staff flag per phone, never resent. Startup: every row from before process start; every 30 s debounce poll: rows > 2 min old |

Before 011: inserts with the new keys (`status`, `meta`) hitting a missing column (`42703` / `PGRST204` / `42804`) retry once without them.

## sms_threads (`app.db.sms_threads`, NEW table in 011)
One row per texting phone (E.164 PK). Never raises; before 011 every call returns `None` / `False` / `[]` (missing
table logged at most once per 10 min) → the webhook only stores messages. Columns: `phone, lead_id, summary,
summary_upto, opted_out, opted_out_at, needs_staff, needs_staff_reason, needs_staff_at, last_inbound_at,
last_outbound_at, pending_since, pending_reply_at, pending_seq, held_reason, processing_until, replied_upto, created_at, updated_at`.
| function | notes |
|---|---|
| `async get(phone) -> dict \| None` | |
| `meta_lock(phone)` (async ctx manager) | short in-memory per-phone lock; the webhook holds it around `sms.insert_inbound` + `touch_inbound` (duplicate-sid check and the read-modify-write of `pending_seq`). ONE uvicorn worker only |
| `async touch_inbound(phone, lead_id, now_iso, debounce_s, max_s) -> dict \| None` | `pending_seq += 1`; `pending_since` if empty; `pending_reply_at = min(pending_since + max_s, now + debounce_s)`; `last_inbound_at = now` |
| `async claim(phone, seq, lease_until_iso, now_iso=None) -> bool` | worker lease, only if `pending_seq == seq` and no live lease (`processing_until` null or < `now_iso`). Optional `now_iso` (default real now) so fake-clock tests and the pipeline use the same clock |
| `async finish(phone, seq, replied_upto_iso, *, clear_pending, held_reason=None) -> bool` | release lease, move `replied_upto`; clears pending only if no newer text arrived |
| `async defer(phone, until_iso, held_reason) -> bool` | quiet hours: keep pending, answer at `until_iso` (08:00 PT) |
| `async fetch_due(now_iso, limit=50) -> list[dict]` | restart recovery + 08:00 release (`phone, pending_reply_at, pending_seq`) |
| `async set_lead(phone, lead_id)` · `set_opt_out(phone, opted_out)` · `set_needs_staff(phone, reason \| None)` · `save_summary(phone, summary, upto_iso)` | `-> bool` |

Opt-out is ALSO copied to `leads.metadata.do_not_text = true`; needs-staff ALSO to `leads.metadata.sms_needs_staff = {reason, at, best_time}` (dashboard reads the lead copy only, never `sms_threads`).

## SMS agent additions in other modules
| function | notes |
|---|---|
| `leads.insert_lead(data, rid="?") -> dict \| None` | `save_contact`: `email=''` (NOT NULL), E.164 phone, `source_campaign='sms_inbound'`, `queue_status='message_sent'`, `sms_sent_at=now`. Also the needs-staff PLACEHOLDER lead (`pipeline.ensure_staff_lead` / `tools.placeholder_row`): `full_name='Unknown texter ***1234'`, `queue_status='manual_follow_up'`, `lead_outcome='manual'`, `metadata={source:'sms_agent', placeholder:true, sms_needs_staff}` — never called (not in `fetch_call_candidates` groups) |
| `leads.set_location_if_empty(lead_id, location, rid="?") -> bool` | SMS agent (`pipeline.remember_location`): ONE `UPDATE ... SET preferred_location WHERE id AND preferred_location IS NULL` (never overwrites). True = a row changed |
| `leads.find_leads_by_phones(phone_variants, limit=10, columns=COLS_CALLER_LOOKUP)` | new optional `columns` |
| `call_logs.fetch_recent_for_lead(lead_id, limit=3) -> list[dict]` | newest first: `created_at, outcome, summary (= notes), ended_reason (= call_status)` |
| `appointments.fetch_past_by_phones(phone_variants, today, limit=5) -> list[dict]` | past visits, newest first, cancelled/rescheduled left out |

## calendar (`app.db.calendar`, re-exported by `app.services.calendar_store`)
Same names/signatures as calendar_store today: `appointment_key`, `get_clinics`, `get_clinicians`, `get_visit_types`,
`get_clinician_services`, `get_clinician_hours`, `get_clinician_time_off`, `get_tebra_appointments`,
`upsert_tebra_appointments`, `replace_tebra_window`, `insert_tebra_appointment`, `get_tebra_appointment`,
`delete_tebra_appointment`, `delete_tebra_appointments_ended_before`, `start_sync_log`, `finish_sync_log`,
plus NEW `async delete_sync_logs_before(utc_dt, rid="?") -> int` (14-day retention).

## faq (`app.db.faq`)
| `async fetch_active_rows(limit=500) -> list[dict] \| None` | faq_service `_load_rows` GET (`None` = error → keep last good cache) |

## Generic layer (only if a one-off query is missing above — tell E2 instead if you can)
`app.db.core`: `select(table, filters, columns="*", order=None, limit=None)`, `select_all(...)` (pages past 1000),
`insert(table, rows, returning=True, on_conflict=None)`, `update(table, filters, data, returning=True)`,
`delete(table, filters, returning=False)`, `rpc(name, args)`. Filters: `eq, neq, lt, lte, gt, gte, in_, is_null,
not_null, is_true, or_, and_` from `app.db.core`. These RAISE `DBError`.

## Notes for E1
- Supabase key: `app.core.config.SUPABASE_SERVER_KEY` (= `SUPABASE_SERVICE_ROLE_KEY` if set, else `SUPABASE_API_KEY`). `SUPABASE_HEADERS` already uses it.
- PII-safe log helpers in `app.core.logger`: `mask_phone(p) -> "***1234"`, `scrub(text) -> text with digit runs ≥7 masked`.
- `supabase_service.*` functions keep their names/signatures (thin wrappers over app/db), so existing call sites keep working.
