import math
import os

CONSUME_PATH = os.getenv("CONSUME_PATH", "/app/consume")
PROCESSED_DIR = os.path.join(CONSUME_PATH, "processed")
FAILED_DIR = os.path.join(CONSUME_PATH, "failed")

API_URL = os.getenv("API_URL", None)
API_KEY = os.getenv("API_KEY", None)

DEFAULT_DATA_PATH = "/app/data"
DATA_PATH = os.getenv("DATA_PATH") or DEFAULT_DATA_PATH

# Report-only by default: deferred statements stay in the inbox. A positive
# value is safe only for producers that close the file before an atomic
# rename into the inbox (see docs/inbox-readiness.md).
DEFAULT_INTAKE_QUARANTINE_SECONDS = 0.0


def parse_quarantine_seconds(raw) -> float:
    """Seconds an unchanged, never-ready statement may wait in the inbox.

    Unset, blank, non-numeric, non-finite, zero or negative values all mean
    ``0``: quarantine is off and deferred files stay in the inbox (counted
    and logged only).
    """
    if raw is None or not str(raw).strip():
        return DEFAULT_INTAKE_QUARANTINE_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_INTAKE_QUARANTINE_SECONDS
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_INTAKE_QUARANTINE_SECONDS
    return value


INTAKE_QUARANTINE_SECONDS = parse_quarantine_seconds(
    os.getenv("INTAKE_QUARANTINE_SECONDS")
)
