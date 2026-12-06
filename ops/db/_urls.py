"""URL helpers shared by reconcile.py / export_staff.py. Never print what these return."""

from __future__ import annotations

import os
import re
import urllib.parse as u
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_POOLER = "aws-1-us-east-1.pooler.supabase.com"


def env_value(name: str) -> str | None:
    """os.environ first, then backend .env (ENV_FILE overrides the path)."""
    if os.environ.get(name):
        return os.environ[name]
    f = Path(os.environ.get("ENV_FILE", BACKEND_DIR / ".env"))
    if f.exists():
        for line in f.read_text().splitlines():
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip("'\"") or None
    return None


def supabase_pooler(raw: str) -> str:
    """db.<ref>.supabase.co is IPv6-only → IPv4 session pooler (same DB, user postgres.<ref>).
    SUPABASE_DIRECT=1 keeps the direct host; SUPABASE_POOLER_HOST overrides the pooler host."""
    p = u.urlsplit(raw)
    m = re.match(r"^db\.([a-z0-9]+)\.supabase\.co$", p.hostname or "")
    if not m or os.environ.get("SUPABASE_DIRECT") == "1":
        return raw
    user = p.username or "postgres"
    if "." not in user:
        user = f"{user}.{m.group(1)}"
    pw = u.quote(u.unquote(p.password or ""), safe="")
    host = os.environ.get("SUPABASE_POOLER_HOST", DEFAULT_POOLER)
    return f"postgresql://{u.quote(user, safe='.')}:{pw}@{host}:5432{p.path or '/postgres'}?{p.query or 'sslmode=require'}"


def resolve(spec: str) -> str:
    """'supabase' → SUPABASE_DB_URL (pooler-rewritten); 'env:NAME' → $NAME (or .env NAME)."""
    if spec == "supabase":
        raw = env_value("SUPABASE_DB_URL")
        if not raw:
            raise SystemExit("SUPABASE_DB_URL not set (env or .env)")
        return supabase_pooler(raw)
    if spec.startswith("env:"):
        v = env_value(spec[4:])
        if not v:
            raise SystemExit(f"{spec[4:]} not set (env or .env)")
        return supabase_pooler(v)
    raise SystemExit("db spec must be 'supabase' or 'env:VARNAME' (URLs are never taken on the command line)")


def label(url: str) -> str:
    """Safe label for logs: 'supabase' or 'host:port' of a non-Supabase target, no credentials."""
    p = u.urlsplit(url)
    return "supabase" if "supabase" in (p.hostname or "") else f"{p.hostname}:{p.port or 5432}"
