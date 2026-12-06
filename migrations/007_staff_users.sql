-- 007: dashboard staff logins (replaces Supabase auth.users). Postgres-on-AWS only.
-- Filled by ops/db/export_staff.py (copies the bcrypt hash from Supabase auth.users).
-- email is stored lower-case (login must lower-case the input). Idempotent.
BEGIN;

CREATE TABLE IF NOT EXISTS public.staff_users (
    id            uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    email         text        NOT NULL UNIQUE CHECK (email = lower(email)),
    password_hash text        NOT NULL,              -- bcrypt ($2a$/$2b$), never plain text
    full_name     text,
    active        boolean     NOT NULL DEFAULT true,
    created_at    timestamptz NOT NULL DEFAULT now()
);

COMMIT;
