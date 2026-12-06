import json
import os
import shutil
from datetime import datetime

from core.helpers.labels import file_label
from core.helpers.logger import log, log_sensitive


def move(src_path, dest_path):
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    shutil.move(src_path, dest_path)
    # File names and archive paths (bank/account names, dates) only go to the
    # sensitive log; the default line carries the opaque file label.
    log(f"file.archived file={file_label(src_path)}")
    log_sensitive(f"Moved {src_path} to {dest_path}")


DEFAULT_UMASK = 0o077


def apply_umask():
    """Set the process umask so files/dirs we create are private to the owner.

    Defaults to ``077`` (files 0600, dirs 0700). Override with the ``UMASK``
    environment variable (octal, e.g. ``027``) if group access is required.
    Returns the umask that was applied.
    """
    raw = os.getenv("UMASK")
    mask = DEFAULT_UMASK
    if raw:
        try:
            mask = int(raw, 8)
        except ValueError:
            log(f"Invalid UMASK value; using {DEFAULT_UMASK:03o}")
    os.umask(mask)
    return mask


def write_json(file_path: str, data: dict):
    """Write JSON to ``file_path`` with owner-only (0600) permissions."""
    try:
        dir_name = os.path.dirname(file_path)
        if dir_name:
            os.makedirs(dir_name, mode=0o700, exist_ok=True)
        fd = os.open(file_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
        try:
            os.chmod(file_path, 0o600)  # tighten files created by older versions
        except OSError:
            pass
    except Exception as e:
        log(f"json.write_failed error={type(e).__name__}")
        log_sensitive(f"Error writing JSON to {file_path}: {e}")
        raise e


def read_json(file_path: str) -> dict:
    if not os.path.exists(file_path):
        return {}

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"json.read_failed error={type(e).__name__}")
        log_sensitive(f"Error reading JSON from {file_path}: {e}")
        return {}


_UNSAFE_PATH_CHARS = ("/", "\\", "\x00")


def safe_path_component(value, default: str = "unknown") -> str:
    """Turn ``value`` into a single, harmless path component.

    ``bank_name``/``account_name`` are user-controlled (settable through the
    dashboard API), so path separators and NUL bytes are replaced, other
    control characters dropped, and empty/``.``/``..`` values replaced by
    ``default``. The result can never escape the directory it is joined to.
    """
    if value is None:
        return default
    text = str(value)
    for ch in _UNSAFE_PATH_CHARS:
        text = text.replace(ch, "_")
    text = "".join(c for c in text if c.isprintable()).strip()
    if text in ("", ".", ".."):
        return default
    return text[:128]


def archive_file(
    base_dir, bank_name, account_name, file_name, from_date=None, to_date=None
):
    now = datetime.now()

    archive_dir = os.path.join(
        base_dir,
        safe_path_component(bank_name),
        safe_path_component(account_name),
        str(now.year),
        now.strftime("%B"),
    )

    # Defence in depth (lexical check): the archive directory must stay
    # inside base_dir.
    base_abs = os.path.abspath(base_dir)
    if os.path.commonpath([base_abs, os.path.abspath(archive_dir)]) != base_abs:
        raise ValueError("Archive path escapes the base directory")

    os.makedirs(archive_dir, exist_ok=True)

    if from_date is not None and to_date is not None:
        date_range = f"{from_date.strftime('%d%b%Y')}-{to_date.strftime('%d%b%Y')}"
        _, ext = os.path.splitext(file_name)
        new_file_name = f"Transactions {date_range}{ext}"
    else:
        timestamp = now.strftime("%Y%m%d_%H%M%S")
        new_file_name = f"Failed {timestamp} {safe_path_component(os.path.basename(str(file_name)), 'file')}"

    return os.path.join(archive_dir, new_file_name)
