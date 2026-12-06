import json
import os
import shutil
import stat
import tempfile
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from core.helpers.errors import ARCHIVE_NOT_REMOVED, ARCHIVE_UNAVAILABLE
from core.helpers.labels import file_label
from core.helpers.logger import log, log_sensitive


class ArchiveError(OSError):
    """Archiving did not complete; the worker did not remove the source.

    ``safe_code`` is the fixed ``last_error`` code recorded in stats.json.
    """

    safe_code = ARCHIVE_NOT_REMOVED


class ArchiveUnavailableError(ArchiveError):
    """The archive destination failed its preflight; nothing was sent to Sure."""

    safe_code = ARCHIVE_UNAVAILABLE


def _make_private_directories(directory: Path) -> None:
    missing = []
    while not directory.is_dir():
        missing.append(directory)
        if directory == directory.parent:
            raise OSError("No archive directory ancestor")
        directory = directory.parent
    for child in reversed(missing):
        child.mkdir(mode=0o700, exist_ok=True)


def _source_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _sync_archive_directory(directory: Path) -> None:
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def check_archive_destination(dest_path: str | Path) -> None:
    """Verify private write, no-replace publication and sync before delivery."""
    directory = Path(dest_path).parent
    try:
        _make_private_directories(directory)
        with tempfile.NamedTemporaryFile(
            dir=directory, prefix=".sure-archive-"
        ) as stage:
            stage.write(b"archive capability probe")
            stage.flush()
            os.fsync(stage.fileno())
            link = Path(f"{stage.name}-link")
            os.link(stage.name, link)
            try:
                _sync_archive_directory(directory)
            finally:
                link.unlink()
    except OSError:
        raise ArchiveUnavailableError(
            "Archive destination unavailable; no Sure writes attempted."
        ) from None


def move(
    src_path: str | Path,
    dest_path: str | Path,
    *,
    expected_identity: tuple[int, int, int, int, int] | None = None,
) -> Path:
    """Archive a regular file privately, without overwriting an existing archive.

    Stage on the archive's volume, then publish with a no-replace hard link.
    If the share cannot provide the required filesystem operations, fail
    closed rather than exposing a partial archive or removing the input.
    With ``expected_identity`` (device, inode, size, mtime_ns, ctime_ns), the
    opened file must still be that object, or nothing is archived.
    """
    source = Path(src_path)
    requested = Path(dest_path)
    destination = requested
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(source, flags), "rb") as original:
            initial = os.fstat(original.fileno())
            if not stat.S_ISREG(initial.st_mode):
                raise OSError("Archive source is not a regular file")
            if (
                expected_identity is not None
                and _source_identity(initial) != expected_identity
            ):
                raise OSError("Archive source is not the expected file")
            _make_private_directories(destination.parent)
            with tempfile.NamedTemporaryFile(
                dir=destination.parent, prefix=".sure-archive-", delete=False
            ) as stage:
                staged = Path(stage.name)
                try:
                    shutil.copyfileobj(original, stage)
                    stage.flush()
                    os.fsync(stage.fileno())
                    if _source_identity(
                        os.fstat(original.fileno())
                    ) != _source_identity(initial):
                        raise OSError("Archive source changed while copying")
                    # Keep the historical name when available. Collisions get
                    # a non-data-derived suffix, even for identical bytes.
                    for _ in range(8):
                        try:
                            os.link(staged, destination)
                            break
                        except FileExistsError:
                            destination = requested.with_name(
                                f"{requested.stem}-{uuid4().hex}{requested.suffix}"
                            )
                    else:
                        raise OSError("Could not allocate a unique archive name")
                finally:
                    staged.unlink(missing_ok=True)

            # Commit the directory entry before touching the source. On an
            # error after publication, retain both copies rather than undoing it.
            _sync_archive_directory(destination.parent)
            if _source_identity(source.stat(follow_symlinks=False)) != _source_identity(
                initial
            ):
                raise OSError("Archive source changed before removal")
        source.unlink()
    except OSError:
        raise ArchiveError(
            "Archiving failed; the worker did not remove the input."
        ) from None
    # File names and archive paths (bank/account names, dates) only go to the
    # sensitive log; the default line carries the opaque file label.
    log(f"file.archived file={file_label(source)}")
    log_sensitive(f"Moved {source} to {destination}")
    return destination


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
    # inside base_dir. Directories are created privately by move() /
    # check_archive_destination().
    base_abs = os.path.abspath(base_dir)
    if os.path.commonpath([base_abs, os.path.abspath(archive_dir)]) != base_abs:
        raise ValueError("Archive path escapes the base directory")

    if from_date is not None and to_date is not None:
        date_range = f"{from_date.strftime('%d%b%Y')}-{to_date.strftime('%d%b%Y')}"
        _, ext = os.path.splitext(file_name)
        new_file_name = f"Transactions {date_range}{ext}"
    else:
        timestamp = now.strftime("%Y%m%d_%H%M%S")
        new_file_name = f"Failed {timestamp} {safe_path_component(os.path.basename(str(file_name)), 'file')}"

    return os.path.join(archive_dir, new_file_name)
