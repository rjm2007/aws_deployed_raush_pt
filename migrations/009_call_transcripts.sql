-- 009_call_transcripts.sql
-- Full call transcripts for the CRM Calls tab (outbound call_logs + inbound_calls).
-- Stored shape (both tables): jsonb array [{"role":"agent"|"patient","text":string,"t":number|null}]
--   t = seconds from call start (1 decimal) or null; NULL column = transcript not saved.
--   Written by /vapi-webhook (app/services/call_transcript.py) and ops/db/backfill_transcripts.py.
-- Additive + idempotent (safe on AWS Postgres and the Supabase rollback copy).

alter table public.call_logs     add column if not exists transcript jsonb;
alter table public.call_logs     add column if not exists started_at timestamptz;
alter table public.call_logs     add column if not exists ended_at   timestamptz;
alter table public.inbound_calls add column if not exists transcript jsonb;

-- call_logs(vapi_call_id) is already indexed by the baseline UNIQUE constraint call_logs_vapi_call_id_unique.
-- backfill: newest rows still missing a transcript
create index if not exists call_logs_missing_transcript_idx
    on public.call_logs (created_at desc) where transcript is null;

notify pgrst, 'reload schema';
