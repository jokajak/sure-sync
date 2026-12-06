import os
from pathlib import Path
from threading import Lock

from parsers.parser import OFX_SUFFIXES
from watchdog.events import FileSystemEventHandler

from core.helpers.logger import log
from worker.handlers import intake_readiness

DEFAULT_STABILITY = intake_readiness.StabilityPolicy()


class OFXHandler(FileSystemEventHandler):
    def __init__(self, process_file, inbox=None, *, policy=DEFAULT_STABILITY):
        self.process_file = process_file
        self.inbox = Path(os.path.abspath(inbox)) if inbox is not None else None
        self.policy = policy
        self._states = {}
        self._lock = Lock()

    def process_existing_files(self, directory):
        self.inbox = Path(os.path.abspath(directory))
        for path in self.inbox.iterdir():
            self._process(path)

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

    def _process_event(self, event, *, deferred_only=False):
        raw = event.dest_path if event.event_type == "moved" else event.src_path
        if not raw:
            return
        inbox = self.inbox or Path(os.path.abspath(os.fsdecode(raw))).parent
        path = intake_readiness.path_from_inbox_event(
            event, inbox, OFX_SUFFIXES, include_modified=deferred_only
        )
        if path is not None:
            self._process(path, deferred_only=deferred_only)

    def _forget(self, raw_path):
        if raw_path:
            path = Path(os.path.abspath(os.fsdecode(raw_path)))
            with self._lock:
                self._states.pop(path, None)

    def _process(self, path, *, deferred_only=False):
        if not intake_readiness.is_candidate(path, OFX_SUFFIXES):
            return
        # Startup scan and observer callbacks can overlap. A single lock also
        # keeps a retained, already-attempted statement from being sent again.
        with self._lock:
            signature = intake_readiness.snapshot(path)
            old = self._states.get(path)
            if deferred_only and (
                old is None or old[0] is not intake_readiness.Readiness.DEFERRED
            ):
                return
            if old is not None and old[1] == signature:
                return

            state, sampled = intake_readiness.observe_readiness(
                path, allowed_suffixes=OFX_SUFFIXES, policy=self.policy
            )
            if state is intake_readiness.Readiness.IGNORED:
                self._states.pop(path, None)
                return

            # If it was replaced after the observed sample, don't pass a
            # different object into the processor; await the new change event.
            if state is intake_readiness.Readiness.READY and (
                sampled is None or intake_readiness.snapshot(path) != sampled
            ):
                state = intake_readiness.Readiness.DEFERRED
            self._states[path] = (state, sampled)
            if state is intake_readiness.Readiness.DEFERRED:
                log("intake.deferred reason=not_ready retry=on_change_or_rename")
                return

            self.process_file(os.fspath(path))
            if intake_readiness.snapshot(path) is None:
                self._states.pop(path, None)
