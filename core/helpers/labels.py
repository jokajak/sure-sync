"""Opaque labels for input statement files.

Statement file names often contain people's names, dates, amounts and
account numbers, which generic redaction cannot recognise. Default logs and
``stats.json`` (served at ``/api/stats``) therefore never contain a file name
or path, only a label ``<format>#<4 hex>-<4 hex>``, e.g. ``ofx#3f9a-2c1b``.
The ID is split in two groups of 4 so that it never contains a run of 6 or
more digits, which ``redact_text`` (applied to every default log line) would
mask as an account number; the label therefore reads the same in logs and in
``stats.json``.

The ID is an HMAC-SHA256 of the file name under a random per-process key: it
is the same for a given name everywhere within one worker run (so a log line
can be matched to the dashboard), cannot be reversed or brute-forced from
short names, and is unlinkable across restarts. Raw names and paths may only
be written with ``log_sensitive()``.
"""

import hashlib
import hmac
import os
import re
import secrets

FILE_FORMATS = ("ofx", "qfx", "qbo", "csv")
UNKNOWN_FORMAT = "file"
LEGACY_FILE = "legacy_file"
FILE_LABEL_RE = re.compile(
    r"(?:%s)#[0-9a-f]{4}-[0-9a-f]{4}" % "|".join(FILE_FORMATS + (UNKNOWN_FORMAT,))
)
_LABEL_KEY = secrets.token_bytes(32)


def file_label(file_name) -> str:
    """Return the safe ``<format>#<id>`` label for ``file_name``.

    Only the base name is used, so a full path and its base name get the same
    label.
    """
    if file_name is None or file_name == "" or file_name == "-":
        return "-"
    name = os.path.basename(str(file_name))
    ext = os.path.splitext(name)[1].lower().lstrip(".")
    fmt = ext if ext in FILE_FORMATS else UNKNOWN_FORMAT
    digest = hmac.new(_LABEL_KEY, name.encode("utf-8", "replace"), hashlib.sha256)
    hex_id = digest.hexdigest()
    return f"{fmt}#{hex_id[:4]}-{hex_id[4:8]}"


def sanitize_stored_file_label(value) -> str:
    """Validate a ``last_file`` value before storing or serving it.

    Anything that is not ``-`` or a strict ``<format>#<4 hex>-<4 hex>`` label (e.g. a
    raw file name written by an older release) becomes ``legacy_file``.
    """
    if value is None or value == "" or value == "-":
        return "-"
    if isinstance(value, str) and FILE_LABEL_RE.fullmatch(value):
        return value
    return LEGACY_FILE
