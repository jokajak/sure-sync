"""Safe, non-sensitive error categories for user-visible state.

Exception text can contain payees, amounts, account numbers and full API
URLs (``requests.HTTPError`` embeds the request URL including its query
string). ``stats.json`` is served by the dashboard at ``/api/stats``, so only
a fixed category plus explicitly safe context is stored there; full exception
text goes to ``log_sensitive()`` only.
"""

import re

import requests

from core.helpers.redact import MASK

UNSUPPORTED_FILE = "unsupported_file"
UNMAPPED_ACCOUNT = "unmapped_account"
PARSE_ERROR = "parse_error"
SURE_API_ERROR = "sure_api_error"
INTERNAL_ERROR = "internal_error"
ARCHIVE_ERROR = "archive_error"
# Archive destination failed its preflight; nothing was sent to Sure.
ARCHIVE_UNAVAILABLE = f"{ARCHIVE_ERROR}:unavailable"
# Archiving failed; the input file was left in place.
ARCHIVE_NOT_REMOVED = f"{ARCHIVE_ERROR}:not_removed"
# The Sure server did not honour the source/external_id idempotency contract
# (#7): a create response did not echo the external_id and source sent.
SURE_IDEMPOTENCY_UNSUPPORTED = "sure_idempotency_unsupported"
# The capability probe could not confirm idempotency; nothing was sent.
SURE_IDEMPOTENCY_NOT_CONFIRMED = f"{SURE_IDEMPOTENCY_UNSUPPORTED}:probe"
# Sure answered for this external_id with an entry whose account, date,
# currency or amount differs from the request: a person has to review it.
SURE_REPLAY_MISMATCH = "sure_replay_mismatch"
# A transaction failed local validation before any request was made.
INVALID_TRANSACTION = "invalid_transaction"
# A final-name statement never became ready (no closing OFX root, junk after
# it, ...) and stayed unchanged for the quarantine period: it was moved to
# failed/ without being parsed or sent to Sure.
INTAKE_INCOMPLETE = "intake_incomplete"
IMPORT_NEEDS_REVIEW = "import_needs_review"


class SafeError(ValueError):
    """An error whose ``safe_message`` may be shown on the dashboard.

    Subclasses ``ValueError`` for compatibility with existing handlers.
    ``safe_message`` must not contain payees, amounts or unmasked identifiers.
    """

    category = INTERNAL_ERROR

    def __init__(self, safe_message: str = ""):
        super().__init__(safe_message)
        self.safe_message = safe_message


class UnsupportedFileError(SafeError):
    category = UNSUPPORTED_FILE


class UnmappedAccountError(SafeError):
    category = UNMAPPED_ACCOUNT


def classify_error(error) -> str:
    """Return a safe ``category[: context]`` string for ``error``.

    Never includes the exception's own message unless it is a ``SafeError``
    whose message matches the closed grammar in ``SAFE_ERROR_RE``; otherwise
    only the bare category is returned.
    """
    # Exceptions may carry a fixed code (e.g. core.helpers.file.ArchiveError).
    safe_code = getattr(error, "safe_code", None)
    if is_safe_error_code(safe_code):
        return safe_code

    if isinstance(error, SafeError):
        if error.safe_message:
            code = f"{error.category}: {error.safe_message}"
            if is_safe_error_code(code):
                return code
        return error.category

    if isinstance(error, requests.HTTPError):
        status = getattr(getattr(error, "response", None), "status_code", None)
        code = f"{SURE_API_ERROR}:{status}"
        return code if is_safe_error_code(code) else SURE_API_ERROR
    if isinstance(error, requests.Timeout):
        return f"{SURE_API_ERROR}:timeout"
    if isinstance(error, requests.ConnectionError):
        return f"{SURE_API_ERROR}:connection"
    if isinstance(error, requests.RequestException):
        # Includes requests.JSONDecodeError (unreadable API reply).
        return SURE_API_ERROR

    # ofxparse raises ValueError/KeyError/IndexError or OfxParserException
    # (UnicodeDecodeError is a ValueError) for malformed statements.
    if isinstance(error, (ValueError, KeyError, IndexError)):
        return PARSE_ERROR
    try:
        from ofxparse.ofxparse import OfxParserException

        if isinstance(error, OfxParserException):
            return PARSE_ERROR
    except ImportError:  # pragma: no cover - ofxparse is a hard dependency
        pass

    return INTERNAL_ERROR


LEGACY_ERROR = "legacy_error"

# One masked account identifier as produced by ``mask_account``: the mask,
# optionally followed by the last 4 alphanumeric characters.
_MASKED_ID = re.escape(MASK) + r"(?:[A-Za-z0-9]{4})?"

# Closed grammar of every ``last_error`` value that may be stored in or
# served from ``stats.json``. Bare codes, plus a fixed set of suffixes; no
# free text is accepted after a known prefix.
SAFE_ERROR_RE = re.compile(
    "|".join(
        (
            "-",
            re.escape(UNSUPPORTED_FILE) + r"(?:: no transactions found)?",
            re.escape(UNMAPPED_ACCOUNT)
            + rf"(?:: account {_MASKED_ID}(?::{_MASKED_ID})? is not mapped)?",
            re.escape(PARSE_ERROR),
            re.escape(SURE_API_ERROR) + r"(?::(?:[0-9]{3}|timeout|connection))?",
            re.escape(INTERNAL_ERROR),
            re.escape(ARCHIVE_ERROR) + r"(?::(?:unavailable|not_removed))?",
            re.escape(LEGACY_ERROR),
            re.escape(SURE_IDEMPOTENCY_UNSUPPORTED) + r"(?::probe)?",
            re.escape(INVALID_TRANSACTION),
            re.escape(SURE_REPLAY_MISMATCH),
            re.escape(INTAKE_INCOMPLETE),
            re.escape(IMPORT_NEEDS_REVIEW),
        )
    )
)


def is_safe_error_code(value) -> bool:
    """True if ``value`` fully matches the closed ``last_error`` grammar."""
    return isinstance(value, str) and SAFE_ERROR_RE.fullmatch(value) is not None


def sanitize_stored_error(value) -> str:
    """Validate a ``last_error`` value before storing or serving it.

    Used both when writing and when loading ``stats.json``. Older releases
    stored raw exception text there, so anything that does not fully match
    ``SAFE_ERROR_RE`` (including a known category followed by free text)
    becomes ``legacy_error``. ``None``/empty mean "no error" (``-``).
    """
    if value is None or value == "":
        return "-"
    return value if is_safe_error_code(value) else LEGACY_ERROR


# Final states of an idempotent delivery (``TransactionsClient.
# deliver_with_retry``): fixed words, ``failed:`` followed by a code from the
# closed ``last_error`` grammar above, or ``review:`` followed by one of
# ``REVIEW_CODES``.
DELIVERY_CREATED = "created"
DELIVERY_EXISTING = "existing"
DELIVERY_AMBIGUOUS = "ambiguous"
DELIVERY_FAILED_PREFIX = "failed:"
# Sure returned an entry that does not match the request; never "delivered".
DELIVERY_REVIEW_PREFIX = "review:"
REVIEW_CODES = (SURE_REPLAY_MISMATCH, SURE_IDEMPOTENCY_UNSUPPORTED)


def delivery_failed(code: str) -> str:
    """``failed:<code>`` for a safe ``code``; unsafe codes become ``internal_error``."""
    return DELIVERY_FAILED_PREFIX + (
        code if is_safe_error_code(code) else INTERNAL_ERROR
    )


def delivery_review(code: str) -> str:
    """``review:<code>`` for a review code; anything else becomes a mismatch."""
    return DELIVERY_REVIEW_PREFIX + (
        code if code in REVIEW_CODES else SURE_REPLAY_MISMATCH
    )


def is_safe_delivery_state(value) -> bool:
    """True if ``value`` is a valid final delivery state."""
    if not isinstance(value, str):
        return False
    if value in (DELIVERY_CREATED, DELIVERY_EXISTING, DELIVERY_AMBIGUOUS):
        return True
    if value.startswith(DELIVERY_FAILED_PREFIX):
        code = value[len(DELIVERY_FAILED_PREFIX) :]
        return code != "-" and is_safe_error_code(code)
    if value.startswith(DELIVERY_REVIEW_PREFIX):
        return value[len(DELIVERY_REVIEW_PREFIX) :] in REVIEW_CODES
    return False
