-- 005: atomic lead metadata merge (bug 7). NOT APPLIED — the user applies it (see README "How to apply").
--
-- The backend (app/db/leads.update_lead_with_metadata) calls  POST /rest/v1/rpc/merge_lead_metadata
-- Until this function exists it falls back to the old read-modify-write (a concurrent write can be lost).
--
-- One UPDATE statement: sets the plain columns from p_data (only keys that are real columns of leads,
-- values cast by jsonb_populate_record) and merges p_patch into metadata (top-level keys, patch wins).
-- Idempotent: create or replace.

begin;

create or replace function public.merge_lead_metadata(p_lead_id uuid, p_data jsonb, p_patch jsonb)
returns boolean
language plpgsql
security invoker
set search_path = public
as $$
declare
    set_list text;
    n int;
begin
    select string_agg(format('%I = r.%I', a.attname, a.attname), ', ')
      into set_list
      from pg_attribute a
     where a.attrelid = 'public.leads'::regclass
       and a.attnum > 0 and not a.attisdropped
       and a.attname <> 'metadata' and a.attname <> 'id'
       and coalesce(p_data, '{}'::jsonb) ? a.attname;

    execute format(
        'update public.leads l set %s metadata = coalesce(l.metadata, ''{}''::jsonb) || coalesce($1, ''{}''::jsonb)
           from jsonb_populate_record(null::public.leads, coalesce($2, ''{}''::jsonb)) r
          where l.id = $3',
        case when set_list is null then '' else set_list || ',' end)
    using p_patch, p_data, p_lead_id;
    get diagnostics n = row_count;
    return n > 0;
end;
$$;

-- Backend only (service role). Not callable by the browser roles.
revoke all on function public.merge_lead_metadata(uuid, jsonb, jsonb) from public, anon, authenticated;
grant execute on function public.merge_lead_metadata(uuid, jsonb, jsonb) to service_role;

commit;

notify pgrst, 'reload schema';
