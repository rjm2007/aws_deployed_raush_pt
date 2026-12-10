# aws_deployed_raush_pt/ — Rausch PT backend (deployed)

Parent: `../../CLAUDE.md` · Children: `app/CLAUDE.md` (and its subfolders)

FastAPI backend + background schedulers for the Rausch PT voice/SMS agents. Deployed on AWS EC2 with Docker Compose behind Caddy at `https://backend.aibolt.ai` (Swagger: `/docs`). All routes are under `/api/v1`.

## Moving parts
| Piece | File | Runs as |
|---|---|---|
| API (Vapi tool endpoints + webhook) | `app/main.py` → `app/api/*` | container `api` (uvicorn :8000) |
| Outbound lead caller | `scheduler_leads.py` | container `scheduler-leads` |
| Appointment reminders (24hr / 2hr) | `scheduler_reminders.py` | container `scheduler-reminders` |
| New-lead intro SMS (optional) | `scheduler_leads_sms.py` | container `scheduler-leads-sms` |
| Tebra → Supabase calendar sync | `scheduler_tebra_sync.py` | container `scheduler-tebra-sync` |
| Database (Postgres 17, since Dec 6 2026) | `migrations/`, `ops/db/` | container `postgres` (no ports) |
| CRM dashboard + lead form | frontend repo cloned at `~/rausch_form` | container `dashboard` (profile `dashboard`), https://performapractice.aibolt.ai |
| HTTPS reverse proxy | `Caddyfile` | container `caddy` |

## External systems
- **Vapi** — voice agents. Persona **Elliot** (Vapi voice `Elliot`, model `gpt-5.6-terra`, reasoning low, fast tier) on both outbound lead `a4fef714-…` and inbound (ID in `.env`); reminder `cdee681d-…`. Clinic FAQ is inlined in the prompts (no knowledge-base tool). Prompt sources + backups of older configs: `../../backups/vapi/`. GPT-Live test copies (not on any number): outbound `091ef3c2-…`, inbound `c27d440a-…`. Tools are Vapi `apiRequest`/function tools pointing at this API. Vapi MCP in `.mcp.json`.
- **Tebra (Kareo) SOAP 2.1** — patients and appointments. See `app/services/CLAUDE.md`.
- **Database** — LIVE = Postgres container on the EC2 (`DB_BACKEND=pg`, app role `app_rw`; backups hourly/daily in `~/backups` via cron, `ops/server/restore_test.sh`). Supabase (project `aquzwrxukgukrpswjmdj`) is the frozen rollback copy (`DB_BACKEND=rest` + `ops/db/reconcile.py --direction aws-to-supabase`, see `ops/CUTOVER.md`). Tables: `leads`, `appointments`, `inbound_calls`, `call_logs`, `notification_log`, `scheduled_callbacks`, `sms_conversations`. All DB access goes through `app/db/` (`DB_BACKEND=rest` default | `pg`; contract `app/db/INTERFACE.md`). Multi-provider tables (Oct 30 2026, `migrations/`): `clinics`, `clinicians`, `clinician_services`, `clinician_hours`, `clinician_time_off`, `visit_types`, `tebra_appointments` (calendar copy), `tebra_sync_log`. Supabase MCP in `.mcp.json`.
- **Twilio** — two-way SMS. Outbound: intro, confirmations, reminders. Inbound (Dec 2026, built, NOT live until the user switches the Twilio number's webhook): `POST /api/v1/sms/inbound` → SMS agent **Elliot** (`app/sms_agent/`, plain `openai` function calling, tools call the `_v2` booking code in-process). Before the switch the old n8n flow still handles replies.

## SMS agent env (app/core/config.py; safe defaults = agent off, nothing really sent)
| Env | Default | Meaning |
|---|---|---|
| `SMS_AGENT_ENABLED` | `0` | `0` = inbound texts only stored (old one-way behavior, rollback switch). `1` = Elliot replies |
| `SMS_SEND_MODE` | `record` | `record` = replies saved with status `recorded`, never sent to Twilio. `live` = real texts |
| `SMS_WEBHOOK_URL` | empty | Public URL Twilio signs (signature check). Fallback: X-Forwarded-Proto + Host |
| `SMS_SKIP_SIGNATURE` | `0` | Local tests only. Missing `TWILIO_AUTH_TOKEN` → 403 unless this is `1` |
| `SMS_DEBOUNCE_SECONDS` / `SMS_DEBOUNCE_MAX_SECONDS` | `15` / `60` | Burst handling: wait 15s after each text, max 60s, then ONE reply |
| `SMS_QUIET_START` / `SMS_QUIET_END` | `21` / `8` | No outbound texts 9 PM–8 AM America/Los_Angeles (911 line exempt); held replies go out at 8 AM |
| `SMS_RATE_MAX_PER_2MIN` / `SMS_RATE_MAX_PER_DAY` | `15` / `40` | Inbound texts per phone; over → no AI reply + needs-staff flag (a 2-min burst of short texts ≤320 chars total is one message, never limited) |
| `SMS_OWN_KEYWORD_REPLIES` | `0` | `1` = we send the STOP/START/HELP confirmation ourselves. Keep `0` while Twilio Advanced Opt-Out (default on) answers them, else the texter gets two |
| `SMS_AGENT_MODEL` / `SMS_SUMMARY_MODEL` | `gpt-5.6-luna` / `gpt-5.6-luna` | Chat model (luna chosen Dec 10 after real-model runs) / background summary model |
| `SMS_SAFETY_CLASSIFIER` | `1` | `0` = no model self-harm check (regex only). On: risky texts get one cheap SMS_SUMMARY_MODEL call (~1 s, 4 s timeout, fail-safe) |
| `SMS_INTENT_CLASSIFIER` | `1` | `0` = no model yes / no check (only exact 'yes' / 'ok' / 👍 ... count as a yes). On: a reply to our pending read-back gets one cheap call (`SMS_INTENT_MODEL`, default the summary model; ~5 s timeout + 1 retry, `SMS_INTENT_CONCURRENCY` 4, fail-safe = no write) |
| `OPENAI_API_KEY` | empty | Comes from the client later. Empty → no AI: texts held + needs-staff ("AI off"); app still starts |
| `SMS_TEST_KEY` | empty | Dashboard SMS test chat (`POST /api/v1/sms/test-chat/reply`, sandbox, sends/writes nothing). Empty or < 16 chars = route 404 (off). Same value must be in the dashboard container env (proxy sends it as `X-SMS-Test-Key`) |
| `SMS_PAUSE_CALL_MINUTES` | `30` | `scheduler_leads.py` skips a lead whose phone texted us within N min (0 = off) |
| `LEADS_SMS_SKIP_IF_TEXTED_DAYS` | `30` | `scheduler_leads_sms.py` sends no intro to a new lead whose phone already texted us in N days (0 = off) |
DB: migration `migrations/011_sms_agent.sql` (sms_conversations `status`/`meta` + unique `twilio_sid`, new `sms_threads`) — written, NOT applied anywhere yet. Without it texts are stored and logged only. Staff flags: `leads.metadata.sms_needs_staff` = `{reason, at, best_time}` (reasons merged with " | ", emergency first: `app/sms_agent/flags.py`), `leads.metadata.do_not_text = true` (dashboard SMS tab shows the needs-staff badge and "Elliot" labels). Offline harness: `../../tests/sms_agent/sim_sms.py --offline`.

## Call flows
1. **Outbound lead:** `scheduler_leads.py` polls `leads` → marks `in_progress` → starts Vapi call with variables `lead_id, patient_name, patient_phone, service, location, today_date` → agent calls `check-availability`, `create-appointment`, `update-lead-status` → `vapi-webhook` writes `call_logs` at end of call.
2. **Reminders:** `scheduler_reminders.py` (cron :05 and :35) sends **Twilio SMS** for tomorrow (24hr) / today (2hr), sets `reminder_sent_*` flags. (README still describes Vapi reminder calls — code now uses SMS.)
3. **Inbound:** caller → Vapi inbound assistant → `inbound-caller-lookup` (skips SMS placeholder leads "Unknown texter ***1234" and old "Text from ***1234"; round 3 local change, NOT deployed), `check-availability`, `create-appointment`, `inbound-lookup-appointments`, `reschedule-appointment`, `confirm-appointment`, `update-inbound-status`.
4. **Inbound SMS (Elliot):** Twilio → `POST /api/v1/sms/inbound` (signature → STOP/START/HELP in code → MMS → store, idempotent on `twilio_sid` → debounce) → one in-process worker answers per phone (`app/sms_agent/pipeline.py`: opt-out / off switch / rate limit / quiet hours / no key gates → agent → `outbox.send_reply`). Details: `app/sms_agent/CLAUDE.md`. A lead who texts is not called for `SMS_PAUSE_CALL_MINUTES`.

## Conventions (follow these)
- Every POST endpoint accepts **two formats**: direct JSON (Swagger) and the Vapi tool-call wrapper `{"message":{"toolCalls":[{"id","function":{"arguments"}}]}}`. Responses go through `build_vapi_response()` → `{"results":[{"toolCallId","result"}]}` and must be **single-line text**.
- Time zone is **America/Los_Angeles**; Tebra start/end times are sent in UTC.
- Booking endpoints are **idempotent** (Vapi retries on network errors) — keep the idempotency checks when editing.
- Each request gets a short `rid` used in every log line; keep that pattern.
- Cancel and reschedule use Tebra **DeleteAppointment** (frees the slot); reschedule = delete old + create new.

## Known limits / gotchas
- **Single calendar (old endpoints):** every v1 booking uses one `PRACTICE_ID/PROVIDER_ID/RESOURCE_ID` from `.env` (all `1`). Availability treats any booking at a location as blocking. Multi-provider booking is the v2 router (test agent only so far).
- Old endpoints book fixed **30 min**; v2 endpoints (`/api/v1/v2/*`, router `app/api/booking_v2.py`) book per clinician: Evaluation 60 min, Follow-up 45 min; clinic hours live in `app/utils/time_utils.py` and are repeated in the Vapi prompts — keep both in sync.
- `scheduler-reminders` is intentionally NOT running — reminder SMS are not sent. Do not start it without asking.
- Outbound calls get variables `patient_first_name` (spoken) and `booking_name` (raw, for Tebra).
- DST is automatic (zoneinfo America/Los_Angeles, Oct 30 2026). `CLINIC_TZ_OFFSET` / `TEBRA_TIMEZONE_OFFSET_FROM_GMT` are legacy and unused for math.
- Multi-provider (in progress): `scheduler_tebra_sync.py` copies the Tebra calendar to Supabase `tebra_appointments`; `app/services/calendar_store.py` is the only code touching the new tables; `app/utils/availability_engine.py` computes per-clinician slots. Tests: `uv run --python 3.11 --with-requirements requirements.txt --with pytest python -m pytest tests -q`.
- `.env` currently has `LEADS_TEST_POLL_SECONDS` set → outbound scheduler runs in **test mode** (polls every N seconds and skips the office-hours check).

## Running
- Local: `uvicorn app.main:app --reload --port 8000` (needs `.env`).
- Deploy: push → SSH (`../../keys/tebra.pem`) → `cd ~/project && git pull && docker compose up -d --build api scheduler-leads scheduler-leads-sms scheduler-tebra-sync` (scheduler-reminders intentionally off). Full steps: `../../Deployment_steps.md`.
- Logs: `docker logs -f api` or `logs/*.log` on the server.
- Unit tests in `tests/` (pytest; availability engine, DST, sync mapping).

## Secrets
`.env` (all credentials) and `.mcp.json` (Vapi key) are gitignored — never print or commit them.
