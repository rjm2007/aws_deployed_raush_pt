"""
Shared logging.

- `logger`: the shared app logger -> logs/$LOG_FILE (default tebra_debug.log). Every process that imports app/
  (api + 4 schedulers) gets its own LOG_FILE in docker-compose.yml, so no two processes rotate one file.
- `setup_file_logger(name, file, stream=True)`: same setup for the schedulers' own logs (one file each).
Files rotate at 10 MB, 5 old files kept (LOG_MAX_BYTES / LOG_BACKUPS to change).

PII rule: never log patient names, full phone numbers, full request bodies or raw SOAP XML.
Use mask_phone() / scrub() for anything that might contain a phone number.
"""

import logging
import os
import re
from logging.handlers import RotatingFileHandler

LOG_DIR = "logs"
LOG_MAX_BYTES = int(os.getenv("LOG_MAX_BYTES", str(10 * 1024 * 1024)))
LOG_BACKUPS = int(os.getenv("LOG_BACKUPS", "5"))
_FMT = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", "%Y-%m-%d %H:%M:%S")


def setup_file_logger(name: str, filename: str | None = None, stream: bool = False) -> logging.Logger:
    """Logger writing to logs/<filename> (rotating), plus stdout when stream=True. Idempotent.
    filename None -> env LOG_FILE, else tebra_debug.log."""
    filename = filename or (os.getenv("LOG_FILE") or "").strip() or "tebra_debug.log"
    os.makedirs(LOG_DIR, exist_ok=True)
    lg = logging.getLogger(name)
    if lg.handlers:
        return lg
    lg.setLevel(logging.INFO)
    fh = RotatingFileHandler(os.path.join(LOG_DIR, filename), maxBytes=LOG_MAX_BYTES,
                             backupCount=LOG_BACKUPS, encoding="utf-8")
    fh.setFormatter(_FMT)
    lg.addHandler(fh)
    if stream:
        sh = logging.StreamHandler()
        sh.setFormatter(_FMT)
        lg.addHandler(sh)
    return lg


logger = setup_file_logger("tebra_debug")


def mask_phone(phone) -> str:
    """'+19495551234' -> '***1234' (None/empty -> '-')."""
    digits = re.sub(r"\D", "", str(phone or ""))
    return f"***{digits[-4:]}" if digits else "-"


_DIGIT_RUN = re.compile(r"\+?\d[\d().-]{8,}\d")


def scrub(text) -> str | None:
    """Mask every phone-like digit run (10+ digits) in free text, e.g. Twilio error bodies."""
    if text is None:
        return None

    def _m(m):
        d = re.sub(r"\D", "", m.group(0))
        return mask_phone(d) if len(d) >= 10 else m.group(0)

    return _DIGIT_RUN.sub(_m, str(text))
