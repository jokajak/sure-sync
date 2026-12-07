"""Read-only statement readiness checks for the polling inbox watcher.

The caller still selects which formats it accepts, and owns scheduling work.
This helper never changes the inbox, parses rows, or contacts Sure.
"""

import math
import os
import re
import stat
from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from time import monotonic, sleep

from watchdog.events import (
    EVENT_TYPE_CREATED,
    EVENT_TYPE_MODIFIED,
    EVENT_TYPE_MOVED,
    FileSystemEvent,
)

OFX_ONLY = frozenset({".ofx"})
OFX_FAMILY = frozenset({".ofx", ".qfx"})
STATEMENT_SUFFIXES = OFX_FAMILY | {".csv"}
_TEMP_SUFFIXES = (".part", ".partial", ".tmp", ".temp", ".crdownload", ".download")
_FOOTER_TOKENS = re.compile(rb"</ofx\s*>|<!--|<\?|<!\[CDATA\[", re.IGNORECASE)
_FOOTER_BYTES = 8_192


class Readiness(StrEnum):
    READY = "ready"
    IGNORED = "ignored"
    DEFERRED = "deferred"


@dataclass(frozen=True)
class StabilityPolicy:
    """Require consecutive identical observations within a bounded wait."""

    stable_samples: int = 3
    poll_seconds: float = 1.0
    timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        if (
            isinstance(self.stable_samples, bool)
            or not isinstance(self.stable_samples, int)
            or self.stable_samples < 2
            or not math.isfinite(self.poll_seconds)
            or self.poll_seconds <= 0
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds < self.poll_seconds * (self.stable_samples - 1)
        ):
            raise ValueError("Invalid inbox stability policy")


def is_candidate(
    path: str | Path, allowed_suffixes: Collection[str] = OFX_ONLY
) -> bool:
    """Reject temporary names without permitting unsupported formats."""
    candidate = Path(path)
    name = candidate.name.casefold()
    stem = candidate.stem.casefold()
    suffix = candidate.suffix.casefold()
    return (
        bool(name)
        and not name.startswith((".", "~"))
        and not name.endswith("~")
        and not stem.endswith(_TEMP_SUFFIXES)
        and suffix in STATEMENT_SUFFIXES
        and suffix in allowed_suffixes
    )


def path_from_inbox_event(
    event: FileSystemEvent,
    inbox: str | Path,
    allowed_suffixes: Collection[str] = OFX_ONLY,
    *,
    include_modified: bool = False,
) -> Path | None:
    """Return the final inbox path for a create or move-into-inbox event."""
    if event.is_directory:
        return None
    if event.event_type == EVENT_TYPE_CREATED or (
        include_modified and event.event_type == EVENT_TYPE_MODIFIED
    ):
        raw_path = event.src_path
    elif event.event_type == EVENT_TYPE_MOVED:
        raw_path = event.dest_path
    else:
        return None
    if not raw_path:
        return None
    final = Path(os.path.abspath(os.fsdecode(raw_path)))
    if final.parent != Path(os.path.abspath(inbox)):
        return None
    return final if is_candidate(final, allowed_suffixes) else None


def _signature(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def snapshot(path: Path) -> tuple[int, int, int, int, int] | None:
    """Return a regular file's identity and observed modification metadata."""
    try:
        info = path.stat(follow_symlinks=False)
    except OSError:
        return None
    return _signature(info) if stat.S_ISREG(info.st_mode) else None


def _has_root_close(tail: bytes) -> bool:
    # Scan footer tokens left to right so an OFX-looking close inside a
    # comment, processing instruction, or CDATA isn't mistaken for EOF.
    # After the root, XML permits only whitespace, comments and PIs.
    cursor = 0
    closed = False
    while (token := _FOOTER_TOKENS.search(tail, cursor)) is not None:
        if closed and tail[cursor : token.start()].strip():
            return False
        marker = token.group().lower()
        if marker.startswith(b"</"):
            if closed:
                return False
            closed = True
            cursor = token.end()
            continue
        if marker == b"<!--":
            stop = b"-->"
        elif marker == b"<?":
            stop = b"?>"
        elif closed:
            return False
        else:
            stop = b"]]>"
        end = tail.find(stop, token.end())
        if end < 0:
            return False
        cursor = end + len(stop)
    return closed and not tail[cursor:].strip()


def _has_complete_footer(path: Path, expected: os.stat_result) -> bool:
    # Don't follow a link or block on a FIFO substituted after lstat.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as source:
        if _signature(os.fstat(source.fileno())) != _signature(expected):
            return False
        source.seek(max(0, expected.st_size - _FOOTER_BYTES))
        tail = source.read(_FOOTER_BYTES)
        return (
            _has_root_close(tail)
            and _signature(os.fstat(source.fileno())) == _signature(expected)
            and _signature(path.stat(follow_symlinks=False)) == _signature(expected)
        )


def observe_readiness(
    path: str | Path,
    *,
    allowed_suffixes: Collection[str] = OFX_ONLY,
    policy: StabilityPolicy = StabilityPolicy(),
) -> tuple[Readiness, tuple[int, int, int, int, int] | None]:
    """Check a visible final-name statement without modifying it.

    A quiet size/mtime is not proof a copy completed: also require a closing
    OFX root tag and check that we read the same regular file we sampled.
    Producers should still publish by atomic rename, not resume writing a
    final-name file after it looks complete. CSV has no reliable terminator;
    its opt-in producer must publish by atomic rename.
    """
    path = Path(path)
    if not is_candidate(path, allowed_suffixes):
        return Readiness.IGNORED, None

    deadline = monotonic() + policy.timeout_seconds
    previous = None
    stable_samples = 0
    while True:
        try:
            info = path.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                return Readiness.IGNORED, None
            signature = _signature(info)
            stable_samples = stable_samples + 1 if signature == previous else 1
            previous = signature
            if (
                stable_samples >= policy.stable_samples
                and info.st_size
                and (path.suffix.lower() == ".csv" or _has_complete_footer(path, info))
            ):
                return Readiness.READY, signature
        except FileNotFoundError:
            return Readiness.IGNORED, None
        except OSError:
            # A transient shared-volume error must not be counted as a sample.
            previous = None
            stable_samples = 0

        remaining = deadline - monotonic()
        if remaining < policy.poll_seconds:
            return Readiness.DEFERRED, previous
        sleep(policy.poll_seconds)


def wait_for_ready(
    path: str | Path,
    *,
    allowed_suffixes: Collection[str] = OFX_ONLY,
    policy: StabilityPolicy = StabilityPolicy(),
) -> Readiness:
    """Return the status alone for callers that do not dispatch the file."""
    status, _ = observe_readiness(
        path, allowed_suffixes=allowed_suffixes, policy=policy
    )
    return status
