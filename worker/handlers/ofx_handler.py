import os
import stat
from pathlib import Path
from threading import Lock
from typing import NamedTuple

from parsers.parser import OFX_SUFFIXES
from watchdog.events import FileSystemEventHandler

from core.helpers.errors import INTAKE_INCOMPLETE, classify_error
from core.helpers.file import ArchiveError, archive_file, move
from core.helpers.labels import file_label
from core.helpers.logger import log, log_sensitive
from worker.handlers import intake_readiness
from worker.milestone_route import BROWSER_UPLOAD_PREFIX

Readiness = intake_readiness.Readiness
DEFAULT_STABILITY = intake_readiness.StabilityPolicy()
# Upper bound between sweeps of deferred files; shorter for short quiet periods.
MAX_SWEEP_INTERVAL_SECONDS = 30.0


def quick_policy(policy):
    """One quick look: ``stable_samples`` samples ``poll_seconds`` apart, no retry.

    The half-poll margin absorbs sleep overshoot so the last sample is taken
    but no further one is waited for.
    """
    return intake_readiness.StabilityPolicy(
        stable_samples=policy.stable_samples,
        poll_seconds=policy.poll_seconds,
        timeout_seconds=policy.poll_seconds * (policy.stable_samples - 0.5),
    )


class _Entry(NamedTuple):
    state: Readiness
    signature: tuple | None
    # Monotonic time the file was first deferred with this signature.
    deferred_since: float | None = None


class OFXHandler(FileSystemEventHandler):
    def __init__(
        self,
        process_file,
        inbox=None,
        *,
        policy=DEFAULT_STABILITY,
        allowed_suffixes=OFX_SUFFIXES,
        browser_prefix=None,
        failed_dir=None,
        quarantine_seconds=0,
        stats=None,
        stats_path=None,
    ):
        self.process_file = process_file
        self.inbox = Path(os.path.abspath(inbox)) if inbox is not None else None
        self.allowed_suffixes = frozenset(allowed_suffixes)
        self.browser_prefix = browser_prefix
        self.policy = policy
        self.startup_policy = quick_policy(policy)
        self.failed_dir = failed_dir
        self.quarantine_seconds = quarantine_seconds
        self.stats = stats
        self.stats_path = stats_path
        self._states = {}
        self._lock = Lock()

    @property
    def quarantine_enabled(self):
        return self.failed_dir is not None and self.quarantine_seconds > 0

    @property
    def sweep_interval_seconds(self):
        if not self.quarantine_enabled:
            return MAX_SWEEP_INTERVAL_SECONDS
        return min(MAX_SWEEP_INTERVAL_SECONDS, max(1.0, self.quarantine_seconds / 10))

    @property
    def deferred_count(self):
        return sum(1 for e in self._states.values() if e.state is Readiness.DEFERRED)

    def process_existing_files(self, directory):
        self.inbox = Path(os.path.abspath(directory))
        # A single quick look per file keeps a restart bounded however many
        # stuck statements wait in the inbox; files that aren't ready stay
        # DEFERRED for change events and sweep_deferred().
        for path in self.inbox.iterdir():
            self._process(path, policy=self.startup_policy)

    def on_created(self, event):
        self._process_event(event)

    def on_moved(self, event):
        if not event.is_directory:
            self._forget(event.src_path)
            self._process_event(event)

    def on_modified(self, event):
        self._process_event(event, deferred_only=True)

    def on_deleted(self, event):
        if not event.is_directory:
            self._forget(event.src_path)

    def sweep_deferred(self):
        """Re-check deferred files; quarantine ones unchanged past the quiet period.

        Called periodically from the worker's main loop, because a stuck file
        produces no events. Costs one lstat per deferred file unless its
        signature changed (then it is re-observed, like a modify event).
        Never parses a file or contacts Sure.
        """
        with self._lock:
            for path, entry in list(self._states.items()):
                if entry.state is not Readiness.DEFERRED:
                    continue
                current = intake_readiness.snapshot(path)
                if current is None:
                    if self._is_gone(path):
                        self._states.pop(path, None)
                    continue
                if current != entry.signature:
                    self._observe(path, self.policy)
                    continue
                if (
                    self.quarantine_enabled
                    and intake_readiness.monotonic() - entry.deferred_since
                    >= self.quarantine_seconds
                ):
                    self._quarantine(path, entry)
            self._publish_deferred_count()

    def _process_event(self, event, *, deferred_only=False):
        raw = event.dest_path if event.event_type == "moved" else event.src_path
        if not raw:
            return
        inbox = self.inbox or Path(os.path.abspath(os.fsdecode(raw))).parent
        path = intake_readiness.path_from_inbox_event(
            event, inbox, self.allowed_suffixes, include_modified=deferred_only
        )
        if path is not None:
            self._process(path, deferred_only=deferred_only)

    def _forget(self, raw_path):
        if raw_path:
            path = Path(os.path.abspath(os.fsdecode(raw_path)))
            with self._lock:
                self._states.pop(path, None)
                self._publish_deferred_count()

    def _process(self, path, *, deferred_only=False, policy=None):
        if path.name.startswith(BROWSER_UPLOAD_PREFIX) and (
            self.browser_prefix is None or not path.name.startswith(self.browser_prefix)
        ):
            return
        if not intake_readiness.is_candidate(path, self.allowed_suffixes):
            return
        # Startup scan, observer callbacks and sweeps can overlap. A single
        # lock also keeps a retained, already-attempted statement from being
        # sent again.
        with self._lock:
            signature = intake_readiness.snapshot(path)
            old = self._states.get(path)
            if deferred_only and (old is None or old.state is not Readiness.DEFERRED):
                return
            if old is not None and old.signature == signature:
                return
            self._observe(path, policy or self.policy)
            self._publish_deferred_count()

    def _observe(self, path, policy):
        """Observe ``path`` and dispatch it if ready. Caller holds the lock."""
        state, sampled = intake_readiness.observe_readiness(
            path, allowed_suffixes=self.allowed_suffixes, policy=policy
        )
        if state is Readiness.IGNORED:
            self._states.pop(path, None)
            return

        # If it was replaced after the observed sample, don't pass a
        # different object into the processor; await the new change event.
        if state is Readiness.READY and (
            sampled is None or intake_readiness.snapshot(path) != sampled
        ):
            state = Readiness.DEFERRED
        if state is Readiness.DEFERRED:
            self._states[path] = _Entry(state, sampled, intake_readiness.monotonic())
            log(
                f"intake.deferred file={file_label(path.name)} reason=not_ready "
                "retry=on_change_or_rename"
            )
            log_sensitive(f"Deferred inbox file: {path.name}")
            return

        self._states[path] = _Entry(state, sampled)
        self.process_file(os.fspath(path))
        if intake_readiness.snapshot(path) is None:
            self._states.pop(path, None)

    def _quarantine(self, path, entry):
        """Move a stuck statement to failed/ unparsed. Caller holds the lock."""
        label = file_label(path.name)
        target = archive_file(self.failed_dir, None, None, path.name)
        try:
            # Never follows a link, and refuses an object other than the one
            # whose unchanged signature started the quiet period.
            move(path, target, expected_identity=entry.signature)
        except ArchiveError as error:
            if intake_readiness.snapshot(path) != entry.signature:
                # Changed or swapped just before the move: start over.
                log(f"intake.quarantine_skipped file={label} reason=changed")
                self._observe(path, self.policy)
                return
            log(f"file.archive_failed file={label} error={classify_error(error)}")
            log_sensitive(f"Quarantining {path.name} failed: {error}")
            # Retry after another quiet period rather than on every sweep.
            self._states[path] = entry._replace(
                deferred_since=intake_readiness.monotonic()
            )
            return

        self._states.pop(path, None)
        log(f"intake.quarantined file={label} error={INTAKE_INCOMPLETE}")
        if self.stats is not None:
            self.stats.on_failure(path.name, INTAKE_INCOMPLETE, self.stats_path)

    @staticmethod
    def _is_gone(path):
        # Forget a vanished or non-regular entry, not one hit by a transient
        # shared-volume error.
        try:
            info = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return not stat.S_ISREG(info.st_mode)

    def _publish_deferred_count(self):
        if self.stats is not None:
            self.stats.set_deferred(self.deferred_count, self.stats_path)
