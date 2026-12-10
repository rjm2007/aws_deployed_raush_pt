-- 011_sms_agent.sql — two-way SMS agent "Elliot" (app/sms_agent, POST /api/v1/sms/inbound).
-- NOT APPLIED anywhere yet. Additive + idempotent (safe twice; safe on AWS Postgres and the Supabase rollback copy).
-- The backend works before this is applied: inserts retry without status/meta, sms_threads calls return None
-- (texts are stored, the agent does not reply).
--
-- 1. sms_conversations: status + meta columns, unique twilio_sid (duplicate Twilio webhooks stored once).
-- 2. sms_threads: one row per texting phone (opt-out, needs-staff flag, summary, debounce state).

begin;

-- ── 1. sms_conversations ───────────────────────────────────────────────────
alter table public.sms_conversations add column if not exists status text default 'sent';
alter table public.sms_conversations add column if not exists meta jsonb;

do $$
begin
    if not exists (select 1 from pg_constraint where conname = 'sms_conversations_status_check') then
        alter table public.sms_conversations add constraint sms_conversations_status_check
            check (status is null or status in ('sent', 'recorded', 'failed', 'received', 'sending', 'skipped'));
    end if;
end $$;

-- Old rows: inbound rows are 'received' (none exist yet, but keep it right)
update public.sms_conversations set status = 'received' where direction = 'inbound' and status = 'sent';

-- Duplicate pre-check: stop with a clear error instead of a failed CREATE UNIQUE INDEX
do $$
declare n int;
begin
    select count(*) into n from (
        select twilio_sid from public.sms_conversations
         where twilio_sid is not null group by twilio_sid having count(*) > 1) d;
    if n > 0 then
        raise exception '011: % duplicate twilio_sid values in sms_conversations — clean them up first', n;
    end if;
end $$;

create unique index if not exists sms_conversations_twilio_sid_uniq
    on public.sms_conversations (twilio_sid) where twilio_sid is not null;
create index if not exists idx_sms_conv_phone_created
    on public.sms_conversations (phone_number, created_at desc);
create index if not exists sms_conversations_sending_idx
    on public.sms_conversations (created_at) where status = 'sending';

-- ── 2. sms_threads ─────────────────────────────────────────────────────────
create table if not exists public.sms_threads (
    phone               text primary key,                 -- E.164
    lead_id             uuid references public.leads(id) on delete set null,
    summary             text,
    summary_upto        timestamptz,
    opted_out           boolean not null default false,
    opted_out_at        timestamptz,
    needs_staff         boolean not null default false,
    needs_staff_reason  text,
    needs_staff_at      timestamptz,
    last_inbound_at     timestamptz,
    last_outbound_at    timestamptz,
    pending_since       timestamptz,
    pending_reply_at    timestamptz,
    pending_seq         int not null default 0,
    held_reason         text,
    processing_until    timestamptz,
    replied_upto        timestamptz,
    created_at          timestamptz not null default now(),
    updated_at          timestamptz not null default now()
);

create index if not exists sms_threads_pending_idx
    on public.sms_threads (pending_reply_at) where pending_reply_at is not null;
create index if not exists sms_threads_lead_idx
    on public.sms_threads (lead_id) where lead_id is not null;

-- set_updated_at() exists in the baseline (000); create it if this DB lacks it
create or replace function public.set_updated_at() returns trigger language plpgsql as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

drop trigger if exists sms_threads_set_updated_at on public.sms_threads;
create trigger sms_threads_set_updated_at before update on public.sms_threads
    for each row execute function public.set_updated_at();

-- Grants: backend role app_rw (AWS, migrations/008) when it exists
do $$
begin
    if exists (select 1 from pg_roles where rolname = 'app_rw') then
        grant select, insert, update, delete on public.sms_threads to app_rw;
        grant select, insert, update, delete on public.sms_conversations to app_rw;
    end if;
end $$;

-- RLS like rls_enable.sql (only where that file has been applied, i.e. sms_conversations already has RLS on)
do $$
begin
    if exists (select 1 from pg_class c join pg_namespace n on n.oid = c.relnamespace
                where n.nspname = 'public' and c.relname = 'sms_conversations' and c.relrowsecurity) then
        alter table public.sms_threads enable row level security;
        if exists (select 1 from pg_roles where rolname = 'authenticated')
           and not exists (select 1 from pg_policies where schemaname = 'public' and tablename = 'sms_threads'
                            and policyname = 'authenticated_full_access') then
            create policy authenticated_full_access on public.sms_threads
                for all to authenticated using (true) with check (true);
        end if;
    end if;
end $$;

commit;

notify pgrst, 'reload schema';

-- Rollback (manual, loses thread state):
-- begin;
--   drop table if exists public.sms_threads;
--   drop index if exists public.sms_conversations_twilio_sid_uniq;
--   drop index if exists public.sms_conversations_sending_idx;
--   alter table public.sms_conversations drop constraint if exists sms_conversations_status_check;
--   alter table public.sms_conversations drop column if exists meta;
--   alter table public.sms_conversations drop column if exists status;
-- commit;
