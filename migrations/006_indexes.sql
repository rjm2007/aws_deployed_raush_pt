-- 006: indexes the backend queries need that the Supabase schema does not have yet.
-- Postgres-on-AWS only (applied after 000). Idempotent (IF NOT EXISTS); safe on Supabase too.
-- Already present in 000, so NOT added here:
--   leads(phone) = idx_leads_phone · leads(queue_status) = idx_leads_queue_status_attempts (leading column)
--   appointments(tebra_appointment_id) = unique appointments_tebra_appointment_id_unique
--   inbound_calls(call_id) = unique inbound_calls_call_id_key
BEGIN;

-- caller lookup / idempotency: patient_phone = ANY(...) AND appointment_date >= / = ...
CREATE INDEX IF NOT EXISTS idx_appt_patient_phone_date ON public.appointments (patient_phone, appointment_date);
-- reschedule child lookups (fetch_rescheduled_child / fetch_latest_child / find_reschedule_child_at)
CREATE INDEX IF NOT EXISTS idx_appt_rescheduled_from ON public.appointments (rescheduled_from_id) WHERE rescheduled_from_id IS NOT NULL;
-- SMS dedupe / claim: notification_log by appointment, lead, vapi call
CREATE INDEX IF NOT EXISTS idx_notif_appt_type ON public.notification_log (appointment_id, notification_type);
CREATE INDEX IF NOT EXISTS idx_notif_lead_type ON public.notification_log (lead_id, notification_type);
CREATE INDEX IF NOT EXISTS idx_notif_vapi_call ON public.notification_log (vapi_call_id) WHERE vapi_call_id IS NOT NULL;

COMMIT;
