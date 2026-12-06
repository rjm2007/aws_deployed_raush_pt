# CUTOVER — Supabase + Vercel → AWS EC2 (Part B)

Run only with the user's OK. All commands run **on the server** (`ssh -i keys/tebra.pem ubuntu@18.211.225.178`, then `cd ~/project`) unless marked **[Mac]**. Use `bash` (the helpers below use bash syntax).
Never `cat`/`echo` `.env`, DB URLs, passwords or dumps. Print counts/IDs only.
DB scripts are B1's, see `ops/db/README.md`: `migrate.sh`, `dump_data.sh`, `restore.sh` (`TRUNCATE=1`), `reconcile.py` (`--direction supabase-to-aws|aws-to-supabase`, `--since`, `--dry-run`, `--counts`, `--overwrite`), `export_staff.py`.

Names: project dir `~/project` → docker network `project_default` (check: `docker network ls`); DB `rausch`; superuser `postgres`; app role `app_rw`. `scheduler-reminders` is behind compose profile `reminders` and stays **off**. `dashboard` is behind profile `dashboard`: a plain `up -d` never starts it; start/update it with `docker compose --profile dashboard up -d dashboard`.

## Shell helpers (paste once per SSH session, from step 0.4 on; values are read from .env, never printed)
```bash
cd ~/project
envget(){ grep -E "^$1=" .env | head -1 | cut -d= -f2- | sed -e "s/^[\"']//" -e "s/[\"']\$//"; }
export DOCKER_NET=project_default
export TGT_DB_URL="postgresql://postgres:$(envget POSTGRES_PASSWORD)@postgres:5432/rausch"   # superuser (passwords are alphanumeric, see 0.3)
export APP_RW_PASSWORD="$(envget APP_RW_PASSWORD)"
# reconcile.py / export_staff.py run inside the api image (has asyncpg + .env vars incl. SUPABASE_DB_URL)
RECON(){ docker compose run --rm --no-deps -T -v "$PWD/ops:/code/ops:ro" -e TGT_DB_URL api python ops/db/reconcile.py "$@"; }
STAFF(){ docker compose run --rm --no-deps -T -v "$PWD/ops:/code/ops:ro" -e TGT_DB_URL api python ops/db/export_staff.py "$@"; }
VAPI_ACTIVE(){ curl -fsS -H "Authorization: Bearer $(envget VAPI_API_KEY)" \
  "https://api.vapi.ai/call?limit=100&createdAtGt=$(date -u -d '-3 hours' +%Y-%m-%dT%H:%M:%SZ)" \
  | python3 -c 'import json,sys; c=[x for x in json.load(sys.stdin) if x.get("status")!="ended"]; print(len(c),"active:",[(x["id"],x.get("status")) for x in c])'; }
mkdir -p ~/cutover && chmod 700 ~/cutover
```
`VAPI_ACTIVE` must print `0 active: []` (non-ended statuses: queued, ringing, in-progress, forwarding).

---

## 0. Staging (day before; app stays on `DB_BACKEND=rest`)

0.1 Swap (idempotent): `sudo bash ~/project/ops/server/setup_swap.sh` (the file arrives with the pull in 0.4; on the very first run copy it over with `scp` or run it right after 0.4).

0.2 Clone the frontend repo (public) next to the backend; compose builds the dashboard from it:
```bash
git clone https://github.com/rjm2007/Rausch_Form.git ~/rausch_form     # update later: cd ~/rausch_form && git pull
```

0.3 `.env` edits (`nano .env`, never print). **Before `git pull`** — the new compose refuses to run without `POSTGRES_PASSWORD`.
```bash
cp .env ~/env.bak.$(date -u +%Y%m%dT%H%M%SZ) && chmod 600 ~/env.bak.*
openssl rand -base64 48 | tr -dc 'A-Za-z0-9' | cut -c1-40     # run 3x: POSTGRES_PASSWORD, APP_RW_PASSWORD, AUTH_SECRET
```
Add: `POSTGRES_PASSWORD=`, `APP_RW_PASSWORD=`, `DATABASE_URL=postgresql://app_rw:<APP_RW_PASSWORD>@postgres:5432/rausch`, `AUTH_SECRET=`. Keep `DB_BACKEND=rest` (or unset).
- **Delete the line `LEADS_SMS_POLL_SECONDS=10`** (removed in Part A, unused).
- **FLAG: `LEADS_TEST_POLL_SECONDS` is still set → outbound scheduler is in TEST MODE (polls every N s, ignores office hours).** Ask the user whether to unset it at cutover; never change it silently.
- `SUPABASE_SERVICE_ROLE_KEY` is not in `.env` → REST backend logs a startup ERROR (anon key used). OK for rollback; note it.

0.4 **Paste the shell helpers, Vapi check, then pull + start** (the api is recreated → ~10 s blip):
```bash
VAPI_ACTIVE                                       # must be 0
git pull origin main
docker compose config --quiet && echo COMPOSE_OK
docker compose up -d postgres && docker compose ps postgres          # wait for (healthy)
docker compose up -d --build api scheduler-leads scheduler-leads-sms scheduler-tebra-sync
docker compose --profile dashboard up -d --build dashboard   # builds from ~/rausch_form (needs swap)
docker compose restart caddy                      # loads performapractice.aibolt.ai; cert issued on first hit
curl -fsS https://backend.aibolt.ai/api/v1/health
```

0.5 Schema + rehearsal (B1):
```bash
ops/db/migrate.sh                                 # 000 baseline, 006 indexes, 007 staff_users, 008 app_rw
ops/db/dump_data.sh ~/cutover/rehearsal.dump      # read-only on Supabase
ops/db/restore.sh   ~/cutover/rehearsal.dump      # empty target → restore + fix sequences + analyze
STAFF --dst env:TGT_DB_URL                        # 1 staff login → staff_users
RECON --direction supabase-to-aws --counts        # mismatched=0
rm -f ~/cutover/rehearsal.dump*
```
Log in once at https://performapractice.aibolt.ai (`curl -sS -o /dev/null -w '%{http_code}\n' https://performapractice.aibolt.ai/` → 200/307). Rehearsal data, not announced.

0.6 Backups cron (`crontab -e` as ubuntu), then a first run + restore test:
```cron
17 * * * * /home/ubuntu/project/ops/server/backup.sh hourly >> /home/ubuntu/backups/backup.log 2>&1
47 10 * * * /home/ubuntu/project/ops/server/backup.sh daily  >> /home/ubuntu/backups/backup.log 2>&1
```
```bash
mkdir -p ~/backups && chmod 700 ~/backups
~/project/ops/server/backup.sh hourly && ~/project/ops/server/restore_test.sh
```
0.7 `free -m; docker stats --no-stream` — all well under caps (table at the end).

---

## 1. Pre-checks (cutover window)
- Outside office hours: after 20:00 or before 06:30 America/Los_Angeles, or Sunday (`TZ=America/Los_Angeles date`).
- `VAPI_ACTIVE` → 0. `df -h /` (≥ 3 GB free), `free -m`.
- Supabase stays untouched (it is the rollback).

## 2. Freeze writers (api stays up → inbound calls still work on Supabase)
```bash
docker compose stop scheduler-leads scheduler-leads-sms scheduler-tebra-sync
```

## 3. Final dump → restore
```bash
ops/db/dump_data.sh ~/cutover/cutover.dump        # also writes ~/cutover/cutover.dump.since (Supabase clock)
TRUNCATE=1 ops/db/restore.sh ~/cutover/cutover.dump   # one transaction: empties public tables (keeps staff_users, app_rw), loads, fixes sequences
STAFF --dst env:TGT_DB_URL                        # idempotent; picks up any staff change
RECON --direction supabase-to-aws --counts        # must end "mismatched=0"
SINCE="$(cat ~/cutover/cutover.dump.since)"; echo "$SINCE"
```

## 4. Switch the app to Postgres
```bash
nano .env                                         # DB_BACKEND=pg
VAPI_ACTIVE                                       # 0 again
docker compose up -d api
docker compose logs --tail 20 api                 # "Application startup complete"
docker exec postgres psql -U postgres -XAtc "select usename,count(*) from pg_stat_activity where datname='rausch' group by 1"
```

## 5. Vercel redirect — right now, before the catch-up
**[Mac / Vercel]** deploy B3's redirect: old Vercel URL → https://performapractice.aibolt.ai, **307**, path kept. Check: `curl -sI https://rausch-form.vercel.app | head -3` → `307` + `location: https://performapractice.aibolt.ai/…`. From here nothing writes to Supabase any more.

## 6. Catch-up reconcile (rows written to Supabase after the dump: Vapi webhook, inbound, old lead form)
```bash
RECON --direction supabase-to-aws --since "$SINCE" --dry-run
RECON --direction supabase-to-aws --since "$SINCE"          # newer-wins; tables without updated_at = insert-only
```
Do not add `--overwrite` / `--sync-deletes` unless the dry-run shows a reason and the user agrees.

## 7. Smoke tests (schedulers still stopped)
```bash
curl -fsS https://backend.aibolt.ai/api/v1/health
curl -fsS -X POST https://backend.aibolt.ai/api/v1/inbound-caller-lookup \
  -H 'Content-Type: application/json' -d '{"phone":"+15555550123"}' | head -c 200; echo     # unknown caller reply, read-only
docker exec postgres psql -U postgres -d rausch -XAtc "select count(*) from appointments where appointment_date >= current_date"
```
- Dashboard: log in at https://performapractice.aibolt.ai, open `/crm-dashboard`, totals = the counts from step 3.
- Lead form: submit `ZZ Cutover Test`, phone `+1 555 555 0199`, then (BEFORE schedulers start, else it gets called/texted):
```bash
docker exec postgres psql -U postgres -d rausch -XAtc "select count(*) from leads where phone like '%5555550199'"   # 1
docker exec postgres psql -U postgres -d rausch -Xc  "delete from leads where phone like '%5555550199'"
```
- Optional real inbound test call from a team phone (voice — needs a human).

## 8. Start schedulers, then prove nothing was missed
```bash
docker compose up -d scheduler-leads scheduler-leads-sms scheduler-tebra-sync     # NOT scheduler-reminders
docker compose ps
RECON --direction supabase-to-aws --since "$SINCE" --dry-run       # must say "rows to write=0"
```
If not 0: run it once without `--dry-run` (no `--overwrite`: newer-wins, insert-only for tables without `updated_at`, so newer AWS rows are never overwritten).
Then `rm -f ~/cutover/cutover.dump` (keep the `.since` file until the rollback window closes).

## 9. First 24 h
- `free -m; docker stats --no-stream` twice a day; `tail ~/backups/backup.log`.
- `docker compose logs --since 1h api | grep -ci error`.
- `~/project/ops/server/restore_test.sh` after 24 h.

---

## ROLLBACK (any time before Supabase is paused)
```bash
docker compose stop scheduler-leads scheduler-leads-sms scheduler-tebra-sync         # 1. stop writers
SINCE="$(cat ~/cutover/cutover.dump.since)"
RECON --direction aws-to-supabase --since "$SINCE" --dry-run                         # 2. see what AWS has that Supabase lacks
nano .env                                                                            # 3. DB_BACKEND=rest
docker compose up -d api                                                             #    (postgres broken? add --no-deps)
RECON --direction aws-to-supabase --since "$SINCE"                                   # 4. real reverse copy (newer-wins) — writes to Supabase, user OK needed
docker compose up -d scheduler-leads scheduler-leads-sms scheduler-tebra-sync         # 5. start writers
curl -fsS https://backend.aibolt.ai/api/v1/health
```
- Vercel: remove the redirect (promote the previous Vercel deployment); `docker compose --profile dashboard stop dashboard`.
- `--sync-deletes` only if rows deleted on AWS must also go from Supabase (check dry-run counts first).
- Code rollback (Part A code is the problem): `git checkout <previous commit>` then `docker compose up -d --build api scheduler-leads scheduler-leads-sms scheduler-tebra-sync`.

## Cleanup (after user sign-off)
- Day 0–1: rotate the Supabase DB password + API keys; remove `SUPABASE_*` from server `.env` only when the rollback window closes.
- Day 7: last Supabase dump kept on the server (`ops/db/dump_data.sh ~/backups/supabase_final_$(date +%F).dump`, 0600), then **pause** the Supabase project; Vercel keeps only the redirect.
- Update `CLAUDE.md` / `Deployment_steps.md` (DB = `postgres` container, backups, dashboard ship step).

---

## Memory budget (t3.small: ~1.9 GiB usable + 2 GiB swap)
| Container | mem_limit | oom_score_adj | Measured locally (idle) |
|---|---|---|---|
| postgres | 512m | -800 (protected) | 20–36 MB |
| api | 384m | -500 (protected) | ~39 MB |
| dashboard | 256m | 0 | n/a (B3 image) |
| scheduler-tebra-sync | 224m | 0 | ~39 MB |
| scheduler-leads | 160m | 0 | ~40 MB |
| scheduler-leads-sms | 128m | 0 | ~21 MB |
| scheduler-reminders | 128m | 0 | off (profile) |
| caddy | 96m | 0 | ~20–40 MB |
| **Caps total (running)** | **1760m** | | |

DB connections: api ≤ 5 + 3 schedulers × ≤ 2 + dashboard (≤ 5) + scripts ≈ 18 of `max_connections` 40 (`app_rw` limit 30).

## Notes / gotchas
- Dashboard image is not built by compose (`pull_policy: never`) and sits in profile `dashboard`, so a plain `docker compose up -d` (and the "nuclear fix") start the backend + caddy without it; performapractice.aibolt.ai returns 502 until it runs. After the nuclear fix, reload it and run `docker compose --profile dashboard up -d dashboard`. Reload: `gunzip -c ~/images/rausch-dashboard-<tag>.tar.gz | docker load && docker tag rausch-dashboard:<tag> rausch-dashboard:latest`.
- Never `docker compose down -v` / `docker volume prune`: `pgdata` is the database, `caddy_data` the TLS certs.
- `depends_on: service_healthy`: api/schedulers wait for postgres even on `DB_BACKEND=rest` (~5 s); if postgres is broken use `--no-deps`.
- Walked end-to-end locally (2026-12-06) with synthetic data: throwaway postgres as "Supabase" + compose postgres, internal network (no egress): migrate → rehearsal → TRUNCATE=1 restore (counts match) → pg switch → catch-up (gap rows copied) → lookup via pg → schedulers up → dry-run 0 → rollback reverse copy (AWS-only rows reached "Supabase") → rest.
