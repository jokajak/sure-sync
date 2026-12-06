from pathlib import Path

import pytest
from watchdog.events import (
    DirCreatedEvent,
    FileCreatedEvent,
    FileModifiedEvent,
    FileMovedEvent,
)

from worker.handlers import intake_readiness as readiness

COMPLETE = b"<OFX><TRNAMT>-5.12\n</OFX>\n"


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 0.0
        on_sleep = None

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds
            if self.on_sleep is not None:
                self.on_sleep(self.now)

    fake = Clock()
    monkeypatch.setattr(readiness, "monotonic", fake.monotonic)
    monkeypatch.setattr(readiness, "sleep", fake.sleep)
    return fake


@pytest.mark.parametrize(
    "name",
    [
        ".hidden.ofx",
        "~pending.ofx",
        "bank.ofx.tmp",
        "bank.part.ofx",
        "bank.crdownload.OFX",
        "bank.ofx~",
        "demo.csv",
    ],
)
def test_ignored_formats_and_temporary_names_are_not_touched(tmp_path, clock, name):
    statement = tmp_path / name
    statement.write_bytes(COMPLETE)

    assert readiness.wait_for_ready(statement) is readiness.Readiness.IGNORED
    assert clock.now == 0
    assert statement.read_bytes() == COMPLETE


def test_complete_startup_file_waits_for_consecutive_samples(tmp_path, clock):
    statement = tmp_path / "statement.OFX"
    statement.write_bytes(COMPLETE)

    assert readiness.wait_for_ready(statement) is readiness.Readiness.READY
    assert clock.now == 2
    assert statement.read_bytes() == COMPLETE


def test_quiet_partial_copy_does_not_pass_when_metadata_is_stable(tmp_path, clock):
    statement = tmp_path / "partial.ofx"
    fragment = b"<OFX><TRNAMT>-5.12\n"
    statement.write_bytes(fragment)

    assert (
        readiness.wait_for_ready(
            statement, policy=readiness.StabilityPolicy(timeout_seconds=4)
        )
        is readiness.Readiness.DEFERRED
    )
    assert clock.now == 4
    assert statement.read_bytes() == fragment


def test_progress_and_replacement_restart_quiet_period(tmp_path, clock):
    statement = tmp_path / "statement.ofx"
    partial = b"<OFX><TRNAMT>-5.1"
    statement.write_bytes(partial)

    def writer(now):
        if now == 1:
            statement.write_bytes(partial + b"2")
        if now == 3:
            temporary = tmp_path / "statement.ofx.part"
            temporary.write_bytes(COMPLETE)
            temporary.replace(statement)

    clock.on_sleep = writer

    assert readiness.wait_for_ready(statement) is readiness.Readiness.READY
    assert clock.now == 5
    assert statement.read_bytes() == COMPLETE


def test_removal_during_wait_does_not_call_ready(tmp_path, clock):
    statement = tmp_path / "vanished.ofx"
    statement.write_bytes(COMPLETE)
    clock.on_sleep = lambda _now: statement.unlink()

    assert readiness.wait_for_ready(statement) is readiness.Readiness.IGNORED
    assert clock.now == 1


def test_symlink_is_ignored_without_following_it(tmp_path):
    real = tmp_path / "real.ofx"
    real.write_bytes(COMPLETE)
    alias = tmp_path / "link.ofx"
    alias.symlink_to(real)

    assert readiness.wait_for_ready(alias) is readiness.Readiness.IGNORED


def test_atomic_rename_event_uses_visible_destination_and_explicit_formats(
    tmp_path, clock
):
    source = tmp_path / "statement.QFX.part"
    final = tmp_path / "statement.QFX"
    source.write_bytes(COMPLETE)
    source.rename(final)
    moved = FileMovedEvent(bytes(source), bytes(final))

    assert readiness.path_from_inbox_event(moved, tmp_path) is None
    destination = readiness.path_from_inbox_event(moved, tmp_path, readiness.OFX_FAMILY)
    assert destination == final
    assert (
        readiness.wait_for_ready(destination, allowed_suffixes=readiness.OFX_FAMILY)
        is readiness.Readiness.READY
    )
    assert (
        readiness.path_from_inbox_event(
            FileMovedEvent(str(final), str(source)), tmp_path
        )
        is None
    )
    assert (
        readiness.path_from_inbox_event(
            FileMovedEvent(str(final), "/outside/test.ofx"), tmp_path
        )
        is None
    )


def test_create_event_ignores_directories_and_non_intake_events(tmp_path):
    final = tmp_path / "fresh.ofx"
    alternate = Path(tmp_path / "subdir" / "nested.ofx")

    assert (
        readiness.path_from_inbox_event(FileCreatedEvent(str(final)), tmp_path) == final
    )
    assert (
        readiness.path_from_inbox_event(FileCreatedEvent(str(alternate)), tmp_path)
        is None
    )
    assert (
        readiness.path_from_inbox_event(FileModifiedEvent(str(final)), tmp_path) is None
    )
    assert (
        readiness.path_from_inbox_event(DirCreatedEvent(str(final)), tmp_path) is None
    )


def test_real_polling_observer_sees_atomic_rename(tmp_path):
    from threading import Event

    from watchdog.events import FileSystemEventHandler
    from watchdog.observers.polling import PollingObserver

    draft = tmp_path / "incoming.ofx.part"
    final = tmp_path / "incoming.ofx"
    draft.write_bytes(COMPLETE)
    accepted = Event()
    policy = readiness.StabilityPolicy(
        stable_samples=2, poll_seconds=0.02, timeout_seconds=1
    )

    class Probe(FileSystemEventHandler):
        def on_moved(self, event):
            path = readiness.path_from_inbox_event(event, tmp_path)
            if (
                path == final
                and readiness.wait_for_ready(path, policy=policy)
                is readiness.Readiness.READY
            ):
                accepted.set()

    observer = PollingObserver(timeout=0.02)
    observer.schedule(Probe(), str(tmp_path), recursive=False)
    observer.start()
    try:
        draft.rename(final)
        assert accepted.wait(4), (
            "polling observer did not route the final move destination"
        )
    finally:
        observer.stop()
        observer.join(timeout=4)

    assert final.read_bytes() == COMPLETE
