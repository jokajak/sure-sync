import os
from datetime import datetime

from core.helpers.redact import redact_text, scrub_secrets

_TRUTHY = {"1", "true", "yes", "on"}


def sensitive_logging_enabled() -> bool:
    """Whether ``log_sensitive`` output is emitted (``LOG_SENSITIVE``, off by default)."""
    return os.getenv("LOG_SENSITIVE", "").strip().lower() in _TRUTHY


def _emit(text: str):
    print(f"{datetime.now().isoformat(timespec='seconds')} | {text}", flush=True)


def log(msg, redact: bool = True):
    """Log a message.

    By default the message is passed through ``redact_text`` (long digit runs
    such as account numbers are masked to their last 4 digits and URL query
    strings are removed). ``redact=False`` skips that, but the configured API
    key is *always* scrubbed.

    Call sites that log transaction details (payee, amount, account ids, raw
    API responses) should use ``log_sensitive`` instead so those details are
    only written when explicitly enabled.
    """
    text = redact_text(msg) if redact else scrub_secrets(msg)
    _emit(text)


def log_sensitive(msg):
    """Log detailed/sensitive data only when ``LOG_SENSITIVE=true``.

    Intended for debugging; such output is still passed through the default
    redaction (and API-key scrubbing) when emitted.
    """
    if sensitive_logging_enabled():
        log(f"[SENSITIVE] {msg}")
