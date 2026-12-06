-- 008: least-privilege login role for the backend + dashboard (app_rw). Postgres-on-AWS only.
-- Run as the superuser (POSTGRES_USER) with psql, AFTER 000/006/007. Idempotent (re-run = reset password + grants).
-- Password comes from the env var APP_RW_PASSWORD (or psql -v app_rw_password=...). It is NOT in this file.
--   APP_RW_PASSWORD='...' psql "$ADMIN_URL" -f migrations/008_roles.sql
-- app_rw can: connect, read/write rows in public tables, use sequences, run functions.
-- app_rw cannot: create/alter/drop objects, truncate, create roles/dbs, touch other schemas.
\set ON_ERROR_STOP on
\if :{?app_rw_password}
\else
\getenv app_rw_password APP_RW_PASSWORD
\endif
\if :{?app_rw_password}
\else
DO $$ BEGIN RAISE EXCEPTION '008_roles: set APP_RW_PASSWORD (env) or -v app_rw_password=...'; END $$;
\endif

BEGIN;
SELECT format('CREATE ROLE app_rw LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD %L', :'app_rw_password')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_rw') \gexec
SELECT format('ALTER ROLE app_rw LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD %L', :'app_rw_password') \gexec
ALTER ROLE app_rw CONNECTION LIMIT 30;   -- server max_connections=40; keep 10 for postgres/backups
ALTER ROLE app_rw SET statement_timeout = '30s';
ALTER ROLE app_rw SET idle_in_transaction_session_timeout = '60s';

-- nobody but the owner creates objects in public; no default access for PUBLIC
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database()) \gexec
SELECT format('GRANT CONNECT, TEMPORARY ON DATABASE %I TO app_rw', current_database()) \gexec
GRANT USAGE ON SCHEMA public TO app_rw;

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO app_rw;
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO app_rw;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO app_rw;

-- tables/sequences/functions created later by the owner (future migrations) get the same grants
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO app_rw;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO app_rw;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT EXECUTE ON FUNCTIONS TO app_rw;
COMMIT;
