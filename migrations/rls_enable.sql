-- RLS for every table in schema public (bug 1). NOT APPLIED — applying it is a separate user step.
--
-- BEFORE applying:
--   1. Backend .env must have SUPABASE_SERVICE_ROLE_KEY (app/core/config.py uses it when set).
--      service_role bypasses RLS, so the API + schedulers keep working.
--   2. The dashboard signs in with Supabase Auth (role `authenticated`) — it keeps full access via the
--      policy below. The browser anon key (no login) loses all access to patient data.
--   3. Anything that writes with the anon key and no login (e.g. a public lead form posting straight
--      to Supabase) must move to a server route using the service-role key first.
--   4. The GRANT to service_role on the rpc function is in 005; migration 001 granted anon on the
--      multi-provider tables — RLS now blocks anon there too (no anon policy).
--
-- Rollback (per table):  alter table public.<t> disable row level security;
-- Idempotent: safe to run twice.

begin;

do $$
declare
    t record;
begin
    for t in
        select c.relname
          from pg_class c join pg_namespace n on n.oid = c.relnamespace
         where n.nspname = 'public' and c.relkind = 'r'
    loop
        execute format('alter table public.%I enable row level security', t.relname);
        if not exists (select 1 from pg_policies
                        where schemaname = 'public' and tablename = t.relname
                          and policyname = 'authenticated_full_access') then
            execute format(
                'create policy authenticated_full_access on public.%I for all to authenticated using (true) with check (true)',
                t.relname);
        end if;
    end loop;
end $$;

commit;

-- Check: every public table should show rowsecurity = true
-- select tablename, rowsecurity from pg_tables where schemaname = 'public' order by 1;
