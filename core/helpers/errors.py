"""Safe, non-sensitive error categories for user-visible state.

Exception text can contain payees, amounts, account numbers and full API
URLs (``requests.HTTPError`` embeds the request URL including its query
string). ``stats.json`` is served by the dashboard at ``/api/stats``, so only
a fixed category plus explicitly safe context is stored there; full exception
text goes to ``log_sensitive()`` only.
"""

import requests

UNSUPPORTED_FILE = "unsupported_file"
UNMAPPED_ACCOUNT = "unmapped_account"
PARSE_ERROR = "parse_error"
SURE_API_ERROR = "sure_api_error"
INTERNAL_ERROR = "internal_error"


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

    Never includes the exception's own message unless it is a ``SafeError``.
    """
    if isinstance(error, SafeError):
        return (
            f"{error.category}: {error.safe_message}"
            if error.safe_message
            else error.category
        )

    if isinstance(error, requests.HTTPError):
        status = getattr(getattr(error, "response", None), "status_code", None)
        return f"{SURE_API_ERROR}:{status}" if status else SURE_API_ERROR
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


KNOWN_CATEGORIES = (
    UNSUPPORTED_FILE,
    UNMAPPED_ACCOUNT,
    PARSE_ERROR,
    SURE_API_ERROR,
    INTERNAL_ERROR,
)
LEGACY_ERROR = "legacy_error"


def sanitize_stored_error(value) -> str:
    """Sanitise a ``last_error`` value read back from ``stats.json``.

    Older releases stored raw exception text there; anything that does not
    start with a known category is replaced by ``legacy_error``.
    """
    if value is None or value == "-" or value == "":
        return "-"
    text = str(value)
    if text.startswith(KNOWN_CATEGORIES):
        return text
    return LEGACY_ERROR
