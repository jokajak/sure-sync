import math
import os

CONSUME_PATH = os.getenv("CONSUME_PATH", "/app/consume")
PROCESSED_DIR = os.path.join(CONSUME_PATH, "processed")
FAILED_DIR = os.path.join(CONSUME_PATH, "failed")

API_URL = os.getenv("API_URL", None)
API_KEY = os.getenv("API_KEY", None)

DEFAULT_DATA_PATH = "/app/data"
DATA_PATH = os.getenv("DATA_PATH") or DEFAULT_DATA_PATH

DEFAULT_INTAKE_QUARANTINE_SECONDS = 600.0


def parse_quarantine_seconds(raw) -> float:
    """Seconds an unchanged, never-ready statement may wait in the inbox.

    Unset, blank, non-numeric or non-finite values use the default. Zero or a
    negative number disables quarantine (deferred files then stay in the inbox).
    """
    if raw is None or not str(raw).strip():
        return DEFAULT_INTAKE_QUARANTINE_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_INTAKE_QUARANTINE_SECONDS
    return value if math.isfinite(value) else DEFAULT_INTAKE_QUARANTINE_SECONDS


INTAKE_QUARANTINE_SECONDS = parse_quarantine_seconds(
    os.getenv("INTAKE_QUARANTINE_SECONDS")
)
