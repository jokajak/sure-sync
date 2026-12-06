"""Helpers for keeping sensitive financial data and secrets out of logs and
user-visible state (e.g. ``stats.json``).

Defaults are deliberately conservative:

* account numbers / long digit runs (>= 6 consecutive digits) are masked to
  their last 4 digits, so dates (``2026-01-05``) and ordinary amounts
  (``1234.56``) stay readable;
* URL query strings are removed (Sure API errors include ``?search=<payee>``,
  amounts, dates and account ids in the query);
* the configured ``API_KEY`` value and any ``X-Api-Key`` header value are
  always scrubbed.
"""

import os
import re

MASK = "••••"  # "••••"
REDACTED = "[REDACTED]"

# Minimum length of a digit run that is treated as an account number.
DIGIT_RUN_MIN = 6

_DIGIT_RUN_RE = re.compile(r"(?<!\d)\d{%d,}(?!\d)" % DIGIT_RUN_MIN)
_URL_RE = re.compile(
    r"(https?://[^\s?#'\"<>]+)(\?[^\s#'\"<>]*)?(#[^\s'\"<>]*)?", re.IGNORECASE
)
_API_KEY_HEADER_RE = re.compile(
    r"(x-api-key|api[_-]?key)(['\"]?\s*[:=]\s*['\"]?)([^\s'\",}]+)",
    re.IGNORECASE,
)


def mask_account(value, keep: int = 4) -> str:
    """Mask an account identifier, keeping only the last ``keep`` characters.

    ``mask_account("123456789")`` -> ``"••••6789"``. Values no longer than
    ``keep`` are fully masked so short identifiers are not revealed verbatim.
    """
    if value is None:
        return MASK
    text = str(value)
    if not text:
        return MASK
    if len(text) <= keep:
        return MASK
    return f"{MASK}{text[-keep:]}"


def mask_account_key(key) -> str:
    """Mask a ``bank_id:account_id`` mapping key, keeping the last 4 of each part."""
    if key is None:
        return MASK
    text = str(key)
    if ":" in text:
        bank_id, account_id = text.split(":", 1)
        return f"{mask_account(bank_id)}:{mask_account(account_id)}"
    return mask_account(text)


def redact_url(url) -> str:
    """Strip the query string and fragment from a URL."""
    if url is None:
        return ""
    text = str(url)
    return text.split("#", 1)[0].split("?", 1)[0]


def _secret_values():
    secrets = set()
    try:
        from core import config

        if config.API_KEY:
            secrets.add(config.API_KEY)
    except Exception:  # pragma: no cover - config import must never break logging
        pass
    env_key = os.getenv("API_KEY")
    if env_key:
        secrets.add(env_key)
    # Very short values would cause excessive false-positive scrubbing.
    return sorted((s for s in secrets if len(s) >= 4), key=len, reverse=True)


def scrub_secrets(text) -> str:
    """Remove the configured API key and any ``X-Api-Key: ...`` value."""
    if text is None:
        return ""
    out = str(text)
    for secret in _secret_values():
        out = out.replace(secret, REDACTED)
    out = _API_KEY_HEADER_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", out)
    return out


def _mask_digits(match: re.Match) -> str:
    return mask_account(match.group(0))


def redact_text(text) -> str:
    """Apply all default redactions to free text (log lines, error messages)."""
    if text is None:
        return ""
    out = scrub_secrets(text)
    out = _URL_RE.sub(
        lambda m: m.group(1) + ("?" + REDACTED if m.group(2) else ""), out
    )
    out = _DIGIT_RUN_RE.sub(_mask_digits, out)
    return out
