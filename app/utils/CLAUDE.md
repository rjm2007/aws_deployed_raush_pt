# app/utils/ — pure helpers

Parent: `../CLAUDE.md`

- `time_utils.py` — all slot math, LA time.
  - `get_location_hours()` — clinic hours per location, matched to the client FAQ (Oct 2026): LN Mon–Thu 7–19, Fri 7–18, Sat 8–17 (final, client website, Dec 18 2026; DB rows: migration 012); DP Mon–Fri 7–19; MV Mon–Fri 7–17; DP/MV alternate Saturdays are NOT bookable (unknown which); Fort Fitness unchanged (not in FAQ); Sun closed.
  - `generate_all_slots()` (30-min), `parse_booked_slots()` (Tebra XML → booked times, skips Cancelled), `get_available_slots()`, `get_free_ranges()`, `get_nearest_available_slots()`, `is_valid_clinic_slot()`.
  - Conversions: `parse_time_to_24hr`, `format_12hr`, `to_utc_string`, `iso_utc_z_to_la_parts`, `parse_tebra_local_start_datetime`.
  - Note: old helpers are not split by provider — any booking blocks the slot for the whole location; `parse_booked_slots` blocks the booking's FULL length.
- `availability_engine.py` — pure multi-provider slot engine: `open_slots()`, `first_options()`, `slots_for_date()`, `first_open_dates()`, `nearest_slots()`.
- `booking_v2_logic.py` — pure v2 helpers: `resolve_clinic()`, `normalize_gender()` (caller words only, never names), `match_clinician()` (fuzzy + sound-alike, e.g. "Danyel Simmons", nicknames, ambiguous → ask), `pick_spread()` (different clinician/time; same clinician 3h+ apart), phrasing + `ids_tag()`.
- `parser.py` — `parse_soap_fault`, `coerce_vapi_tool_arguments`, `vapi_response_content` / `build_vapi_response` (collapses to one line — Vapi rejects multi-line results), `extract_vapi_caller_number_from_body`.
- `log_safe.py` — PII-safe log values: `mask_phone` (`***1234`), `safe_args` (names → length, phones → last 4), `body_shape` (request body without values).
- `keyed_lock.py` — `KeyedLocks().hold(key)`: one asyncio.Lock per key, removed when unused (in-process → 1 uvicorn worker).
- `timing.py` — `StepTimer(rid, name).mark(step)` / `.done()` → one `timing total=…ms` log line per request.
- `names.py` — `clean_person_name()` strips test labels/numbers for what agents SAY ("Kris Jorge Test 4" → "Kris"). Keep raw names for Tebra/Supabase.
