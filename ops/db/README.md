# ops/db — Supabase → AWS Postgres migration scripts

Run from the backend folder (`backend/aws_deployed_raush_pt/`). Every script reads DB URLs from env vars or `.env` and never prints them. Only counts are printed. Supabase is only ever READ.

## URLs (never on the command line)
| Var | Meaning |
|---|---|
| `SUPABASE_DB_URL` (.env) | Supabase source. `db.<ref>.supabase.co` is IPv6-only and docker has no IPv6, so scripts rewrite it to the IPv4 **session pooler** `aws-1-us-east-1.pooler.supabase.com:5432` (user `postgres.<ref>`, same DB). `SUPABASE_DIRECT=1` keeps the direct host, `SUPABASE_POOLER_HOST` overrides. |
| `TGT_DB_URL` | AWS Postgres **superuser** URL (`postgres@…/rausch`). Used by migrate/restore/reconcile/export_staff. |
| `DATABASE_URL` | What the api/schedulers/dashboard use: the `app_rw` role. Fallback target for the shell scripts if `TGT_DB_URL` is unset. |
| `APP_RW_PASSWORD` | Password for `app_rw`, read by `008_roles.sql` from the env. |
| `DOCKER_NET` | Docker network the client container joins to reach the target (server: the compose network; postgres has no published port). |

Shell scripts run `psql`/`pg_dump`/`pg_restore` from the `postgres:17` image (no local client needed); files go through stdin/stdout, no bind mounts. Python scripts need `asyncpg`: `uv run --with asyncpg python ops/db/<script>.py …` (or inside the api container, which already has asyncpg).

## Files
| File | What it does |
|---|---|
| `export_schema.sh` | `pg_dump --schema-only --schema=public --no-owner --no-privileges` of Supabase → `clean_schema.py` → `migrations/000_baseline_schema.sql`. Re-run only if the Supabase schema changed. |
| `clean_schema.py` | Strips Supabase-only bits (RLS + policy on clinic_faq, grants, extensions, `CREATE SCHEMA public`, psql `\restrict`); fails if a reference to anon/authenticated/service_role/auth./storage. is left. Keeps 5 functions + 5 triggers. |
| `migrate.sh` | On an EMPTY target: applies `000`, `006`, `007`, then `008` if `APP_RW_PASSWORD` is set. `SKIP_BASE=1` = only 008 (re-run to rotate the password). |
| `dump_data.sh OUT.dump` | Data-only `pg_dump -Fc` of Supabase public (≈200 KB, `staff_users` excluded). Also writes `OUT.dump.since` = Supabase clock just before the dump (use as `--since`). File holds patient data: `umask 077`, delete after use. |
| `restore.sh IN.dump` | Refuses unless target public tables are empty. `TRUNCATE=1` = empty every public table except `staff_users` and load the dump in ONE transaction (any error → nothing changed; schema, grants, `app_rw`, `staff_users` kept). The dump is fully rendered first, so a broken dump fails before anything is sent. Loads with triggers off (keeps `updated_at`/phones exactly), then `fix_sequences.sql`, then `ANALYZE`. Superuser only. (`FORCE=1` was removed and now exits 2.) |
| `fix_sequences.sql` | Sets every owned sequence (clinic_faq, clinician_hours, clinician_time_off, tebra_sync_log) to `max(id)`. Idempotent. |
| `reconcile.py` | Copies rows changed after `--since` from source to target, both directions: `--direction supabase-to-aws` (catch-up) or `aws-to-supabase` (rollback). Same as `--src supabase --dst env:TGT_DB_URL` (or reversed). Candidates: tables with `updated_at` → rows with any timestamp ≥ since; tables without (`notification_log`, `scheduled_callbacks`, `call_logs`, `sms_conversations`, `tebra_*`, config tables) → every row. Rows compared by md5. **Newer wins:** new pks are inserted; a differing row in a table with `updated_at` is updated only if the source `updated_at` is newer (`ON CONFLICT … DO UPDATE … WHERE target.updated_at < EXCLUDED.updated_at`), else counted as `skipped (target newer)`; in tables without `updated_at` existing rows are never changed (`skipped (no updated_at)`) unless `--overwrite`. `--sync-deletes` also deletes target rows missing in source. `--dry-run` writes nothing. `--counts` = row counts per table both sides. One transaction, `session_replication_role=replica` when allowed (keeps `updated_at`, no FK order issues), then bumps sequences. `staff_users` is never touched. |
| `backfill_transcripts.py` | Fills `call_logs.transcript` / `inbound_calls.transcript` (migration `009`) for older calls: for each row with `transcript IS NULL` it reads the call from Vapi with **GET `/call/{id}` only** (`call_logs.vapi_call_id`, `inbound_calls.call_id`; ids that are not UUIDs, e.g. test ids, are skipped) and stores the same `[{role,text,t}]` list the webhook stores (`app/services/call_transcript.py`). Writes are guarded by `transcript IS NULL` (re-run fills 0); `started_at`/`ended_at`/`duration_seconds` are set only where NULL. Flags: `--dry-run`, `--limit N` (page size, default 200: the run pages newest-first with a `(created_at, id)` keyset cursor, reading each candidate once, so rows that can never be filled — no transcript, deleted call, test id — never block older ones), `--since 2026-11-01` (ISO date/time, only calls created at/after it), `--table call_logs\|inbound_calls\|both`, `--rate R` (Vapi req/s, default 4), `--i-know-this-is-prod`. **Fails closed:** exits 2 unless `DB_BACKEND=pg` and `DATABASE_URL` are set in the shell (never falls back to Supabase REST); writing to a non-local host also needs `--i-know-this-is-prod`. 429 honours `Retry-After` (max 3 tries, wait capped at 30 s); 404, 5xx and timeouts are counted, not fatal. Vapi key from `.env` (`VAPI_API_KEY`), never printed. Output: one counts line per table (`scanned eligible filled\|would_fill no_transcript not_found skipped_non_vapi_id errors`), then `done`. |
| `export_staff.py` | Supabase `auth.users` (email lower-cased, bcrypt `encrypted_password`, name, active) → target `staff_users`, upsert on email. Refuses non-bcrypt hashes. Prints counts only. |

Migrations (in `../../migrations/`): `000_baseline_schema.sql` (= Supabase schema incl. 001–004; `005` is not needed on pg — the pg backend merges metadata in SQL), `006_indexes.sql`, `007_staff_users.sql`, `008_roles.sql` (`app_rw`: CRUD on public tables, sequences, functions; no DDL/TRUNCATE; connection limit 30; statement_timeout 30s).

## Order at cutover (server, schedulers stopped, no live call)
```bash
cd ~/project
export DOCKER_NET=<compose network>  TGT_DB_URL='postgresql://postgres:…@postgres:5432/rausch'
export APP_RW_PASSWORD='…'          # same password as in DATABASE_URL of the api
ops/db/migrate.sh                     # 1. schema + indexes + staff_users + app_rw  (first time only)
ops/db/dump_data.sh /home/ubuntu/cutover.dump      # 2. read-only dump of Supabase
ops/db/restore.sh   /home/ubuntu/cutover.dump      # 3. restore + fix sequences + analyze  (re-try: TRUNCATE=1 ops/db/restore.sh …)
TGT_DB_URL=… python ops/db/export_staff.py --dst env:TGT_DB_URL                  # 4. dashboard login
python ops/db/reconcile.py --direction supabase-to-aws --counts                   # 5. counts must match
python ops/db/reconcile.py --direction supabase-to-aws --since "$(cat /home/ubuntu/cutover.dump.since)" --dry-run
python ops/db/reconcile.py --direction supabase-to-aws --since "$(cat /home/ubuntu/cutover.dump.since)"   # 6. catch-up
# 7. switch env DB_BACKEND=pg + DATABASE_URL (app_rw), docker compose up -d, smoke tests
rm /home/ubuntu/cutover.dump*         # 8. dump holds patient data
```
Transcript backfill (after `009` is applied; dry-run first, then the real run):
```bash
docker compose run --rm -v "$PWD/ops:/code/ops:ro" -e DB_BACKEND=pg api python ops/db/backfill_transcripts.py --dry-run
docker compose run --rm -v "$PWD/ops:/code/ops:ro" -e DB_BACKEND=pg api python ops/db/backfill_transcripts.py --i-know-this-is-prod
```
Locally: `DB_BACKEND=pg DATABASE_URL=postgresql://…@127.0.0.1:55432/rausch uv run --python 3.11 --with-requirements requirements.txt --with asyncpg python ops/db/backfill_transcripts.py --dry-run`.

Rollback: set `DB_BACKEND=rest`, then
`python ops/db/reconcile.py --direction aws-to-supabase --since <cutover time> --dry-run` → without `--dry-run` (writes to Supabase — only with the user's OK). Add `--sync-deletes` only if rows were deleted on AWS that must also go in Supabase (it deletes Supabase rows missing on AWS — check the dry-run counts first).

Python on the server: run inside the api container, e.g.
`docker compose run --rm -v "$PWD/ops:/code/ops:ro" -e TGT_DB_URL api python ops/db/reconcile.py …` (api image has asyncpg; `.env` must contain `SUPABASE_DB_URL`; image WORKDIR is `/code`).

## Proved locally (2026-12-06)
Round 2 (synthetic data, two throwaway DBs): target-newer lead skipped, source-newer lead updated, new rows inserted, differing notification_log row left alone (overwritten only with `--overwrite`); restore refuses a filled DB, `FORCE=1` exits 2, broken dump + `TRUNCATE=1` leaves the target untouched, `TRUNCATE=1` restore → 18/18 counts match, `staff_users` kept, `app_rw` can read/insert/update/delete.

Throwaway `postgres:17` (db `rausch`): migrate → dump (Supabase, read-only) → restore → fix_sequences: 18/18 tables same row count, full md5 compare 0 diffs. Reconcile catch-up, delete-sync and app_rw (non-superuser fallback) paths tested. pg smoke of every `app/db` function (as `app_rw`): every read function returns the same result on REST (Supabase) and pg; every write path passes on throwaway rows (cleaned up). pytest 222 passed. Local copy + dump deleted after the checks.
