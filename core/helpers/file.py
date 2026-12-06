import json
import os
import shutil
import stat
import tempfile
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from core.helpers.logger import log


class ArchiveError(OSError):
    """Archiving did not complete; the worker did not remove the source."""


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
        raise ArchiveError(
            "Archive destination unavailable; no Sure writes attempted."
        ) from None


def move(src_path: str | Path, dest_path: str | Path) -> Path:
    """Archive a regular file privately, without overwriting an existing archive.

    Stage on the archive's volume, then publish with a no-replace hard link.
    If the share cannot provide the required filesystem operations, fail
    closed rather than exposing a partial archive or removing the input.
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
    return destination


def write_json(file_path: str, data: dict):
    try:
        dir_name = os.path.dirname(file_path)
        if dir_name:
            os.makedirs(dir_name, exist_ok=True)
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
    except Exception as e:
        log(f"Error writing JSON to {file_path}: {e}")
        raise e


def read_json(file_path: str) -> dict:
    if not os.path.exists(file_path):
        return {}

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"Error reading JSON from {file_path}: {e}")
        return {}


def archive_file(
    base_dir, bank_name, account_name, file_name, from_date=None, to_date=None
):
    now = datetime.now()

    archive_dir = os.path.join(
        base_dir,
        bank_name or "unknown",
        account_name or "unknown",
        str(now.year),
        now.strftime("%B"),
    )

    if from_date is not None and to_date is not None:
        date_range = f"{from_date.strftime('%d%b%Y')}-{to_date.strftime('%d%b%Y')}"
        _, ext = os.path.splitext(file_name)
        new_file_name = f"Transactions {date_range}{ext}"
    else:
        timestamp = now.strftime("%Y%m%d_%H%M%S")
        new_file_name = f"Failed {timestamp} {file_name}"

    return os.path.join(archive_dir, new_file_name)
