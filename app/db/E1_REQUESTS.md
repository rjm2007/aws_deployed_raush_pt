# E1 → E2 requests (app/db additions)

1. `appointments.fetch_by_tebra_ids(tebra_ids: list[str], columns=COLS_V2_BY_TEBRA, rid="?") -> dict[str, dict] | None`
   Batch of `fetch_appointment_by_tebra`: one query `tebra_appointment_id=in.(…)`, order `created_at.desc`;
   result keeps the NEWEST row per tebra id (same pick as the single version). `None` = error. Used by v2 inbound lookup (kills N+1).
2. `calendar.get_tebra_appointments_by_ids(raw_ids: list, rid="?") -> dict[int, dict]`
   Batch of `get_tebra_appointment`: one select `tebra_appointment_id=in.(appointment_key(...))`; key = appointment_key.
   Raises `CalendarStoreError` like the rest of calendar. Used by v2 inbound lookup (kills N+1).

Until these exist E1 runs the single-row calls in parallel (`asyncio.gather`) — same results, more calls.
