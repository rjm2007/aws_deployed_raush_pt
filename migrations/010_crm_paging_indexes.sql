-- 010: indexes for the CRM dashboard's paged board/list and Calls page (frontend lib/db.ts).
-- Postgres-on-AWS (applied after 009). Idempotent (IF NOT EXISTS); indexes only, no data change.
-- The phone expressions are EXACTLY the text of lib/db.ts last10() so the planner can use them:
--   right(regexp_replace(<column>, '[^0-9]', '', 'g'), 10)
-- Already present, so NOT added here:
--   leads(created_at) = idx_leads_created · call_logs(lead_id) = idx_calls_lead_id
--   inbound_calls(appointment_id) = idx_inbound_calls_appointment_id
BEGIN;

-- One card per caller: leads and inbound calls on the same phone (loadCardGroupRows, loadInboundCallsByPhone).
CREATE INDEX IF NOT EXISTS idx_leads_phone_last10
  ON public.leads ((right(regexp_replace(phone, '[^0-9]', '', 'g'), 10)));
CREATE INDEX IF NOT EXISTS idx_inbound_calls_phone_last10
  ON public.inbound_calls ((right(regexp_replace(caller_number, '[^0-9]', '', 'g'), 10)));

-- Calls page: newest first by call time (rows with no time last), id as the tie-break (keyset order); calls_today.
CREATE INDEX IF NOT EXISTS idx_inbound_calls_call_time
  ON public.inbound_calls ((coalesce(started_at, created_at)) DESC NULLS LAST, id DESC);
CREATE INDEX IF NOT EXISTS idx_call_logs_call_time
  ON public.call_logs ((coalesce(started_at, called_at, created_at)) DESC NULLS LAST, id DESC);

-- Open inbound calls (Needs Attention cards; stage moves complete them).
CREATE INDEX IF NOT EXISTS idx_inbound_calls_open
  ON public.inbound_calls (crm_status) WHERE crm_status <> 'complete';

COMMIT;
