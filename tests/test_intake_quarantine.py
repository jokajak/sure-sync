"""Bounded quarantine of inbox statements that never become ready (#79)."""

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

from core import config
from core.helpers import file as file_helpers
from core.helpers.errors import INTAKE_INCOMPLETE, is_safe_error_code
from core.helpers.labels import file_label
from core.models.stats import AppStats
from worker.handlers import intake_readiness as readiness

COMPLETE = b"<OFX><TRNAMT>-5.12\n</OFX>\n"
STUCK = b"<OFX><TRNAMT>-5.12\n"
QUIET = 600.0
FROZEN_NOW = datetime(2026, 1, 2, 3, 4, 5)


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 0.0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    fake = Clock()
    monkeypatch.setattr(readiness, "monotonic", fake.monotonic)
    monkeypatch.setattr(readiness, "sleep", fake.sleep)
    return fake


@pytest.fixture
def handler_module(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "worker"))
    from handlers.ofx_handler import OFXHandler

    return sys.modules[OFXHandler.__module__]


@pytest.fixture
def frozen_archive_time(monkeypatch):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return FROZEN_NOW

    monkeypatch.setattr(file_helpers, "datetime", Frozen)


@pytest.fixture
def setup(tmp_path, clock, handler_module, frozen_archive_time):
    inbox = tmp_path / "consume"
    inbox.mkdir()
    failed = inbox / "failed"
    stats_path = tmp_path / "data" / "stats.json"
    stats = AppStats()
    handled = []

    def make(quarantine_seconds=QUIET, **kwargs):
        return handler_module.OFXHandler(
            handled.append,
            inbox,
            failed_dir=str(failed),
            quarantine_seconds=quarantine_seconds,
            stats=stats,
            stats_path=str(stats_path),
            **kwargs,
        )

    return inbox, failed, stats, stats_path, handled, make


def failed_files(failed):
    return (
        sorted(p for p in failed.rglob("*") if p.is_file()) if failed.exists() else []
    )


def test_deferred_log_carries_label_not_name(setup, capsys):
    inbox, _, _, _, _, make = setup
    path = inbox / "Jane Doe 2026-01 checking 12345678.ofx"
    path.write_bytes(STUCK)

    make().process_existing_files(inbox)

    out = capsys.readouterr()
    assert f"intake.deferred file={file_label(path.name)} reason=not_ready" in out.out
    assert path.name not in out.out + out.err
    assert "Jane Doe" not in out.out + out.err


def test_stuck_file_moves_to_failed_after_quiet_period(setup, clock, capsys):
    inbox, failed, stats, stats_path, handled, make = setup
    path = inbox / "private-export.ofx"
    path.write_bytes(STUCK)
    handler = make()
    # A previous failure already holds the historical archive name.
    occupied = Path(file_helpers.archive_file(str(failed), None, None, path.name))
    occupied.parent.mkdir(parents=True)
    occupied.write_bytes(b"earlier")

    handler.process_existing_files(inbox)
    assert handler.deferred_count == 1
    assert json.loads(stats_path.read_text())["deferred"] == 1

    clock.now += QUIET - 1
    handler.sweep_deferred()
    assert path.exists()

    clock.now += 2
    handler.sweep_deferred()

    assert handled == []
    assert not path.exists()
    assert occupied.read_bytes() == b"earlier"
    moved = [p for p in failed_files(failed) if p != occupied]
    assert len(moved) == 1
    assert moved[0].parent == occupied.parent
    assert moved[0].name.startswith(f"{occupied.stem}-")
    assert moved[0].suffix == ".ofx"
    assert moved[0].read_bytes() == STUCK
    assert handler.deferred_count == 0
    assert handler._states == {}

    saved = json.loads(stats_path.read_text())
    assert saved["deferred"] == 0
    assert saved["metrics"]["failed"] == 1
    assert saved["last_error"] == INTAKE_INCOMPLETE
    assert saved["last_file"] == file_label(path.name)
    out = capsys.readouterr().out
    assert f"intake.quarantined file={file_label(path.name)}" in out
    assert path.name not in out

    # Nothing left to do on later sweeps.
    clock.now += QUIET * 2
    handler.sweep_deferred()
    assert handled == []


def test_file_that_changes_before_deadline_is_not_quarantined(setup, clock):
    inbox, failed, _, _, handled, make = setup
    path = inbox / "slow.ofx"
    path.write_bytes(STUCK)
    handler = make()
    handler.process_existing_files(inbox)

    clock.now += QUIET / 2
    path.write_bytes(STUCK + b"<STMTTRN>")
    handler.sweep_deferred()  # changed: re-observed, timer restarts
    restarted = clock.now

    clock.now = restarted + QUIET - 1
    handler.sweep_deferred()
    assert path.read_bytes() == STUCK + b"<STMTTRN>"
    assert failed_files(failed) == []
    assert handled == []

    clock.now = restarted + QUIET
    handler.sweep_deferred()
    assert not path.exists()
    assert len(failed_files(failed)) == 1


def test_changed_file_that_became_ready_is_processed_not_quarantined(setup, clock):
    inbox, failed, _, _, handled, make = setup
    path = inbox / "finished-late.ofx"
    path.write_bytes(STUCK)
    handler = make()
    handler.process_existing_files(inbox)

    clock.now += QUIET * 2
    path.write_bytes(COMPLETE)
    handler.sweep_deferred()

    assert handled == [str(path)]
    assert failed_files(failed) == []


def test_file_swapped_just_before_move_is_not_quarantined(
    setup, clock, handler_module, monkeypatch
):
    inbox, failed, stats, _, handled, make = setup
    path = inbox / "swapped.ofx"
    path.write_bytes(STUCK)
    handler = make()
    handler.process_existing_files(inbox)
    real_move = handler_module.move
    replacement = STUCK + b"<NEW>"

    def swap_then_move(source, target, **kwargs):
        staged = inbox / "swapped.ofx.part"
        staged.write_bytes(replacement)
        staged.replace(source)
        return real_move(source, target, **kwargs)

    monkeypatch.setattr(handler_module, "move", swap_then_move)
    clock.now += QUIET
    handler.sweep_deferred()

    assert path.read_bytes() == replacement
    assert failed_files(failed) == []
    assert handled == []
    assert stats.metrics.failed == 0
    entry = handler._states[path]
    assert entry.state is readiness.Readiness.DEFERRED
    assert entry.signature == readiness.snapshot(path)
    assert entry.deferred_since >= QUIET


@pytest.mark.parametrize("quarantine_seconds", [0, -5])
def test_quarantine_disabled_by_config(setup, clock, quarantine_seconds):
    inbox, failed, _, _, handled, make = setup
    path = inbox / "kept.ofx"
    path.write_bytes(STUCK)
    handler = make(quarantine_seconds=quarantine_seconds)
    handler.process_existing_files(inbox)

    clock.now += 10 * QUIET
    handler.sweep_deferred()

    assert path.read_bytes() == STUCK
    assert failed_files(failed) == []
    assert handled == []
    assert handler.deferred_count == 1


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 600.0),
        ("", 600.0),
        ("  ", 600.0),
        ("soon", 600.0),
        ("nan", 600.0),
        ("inf", 600.0),
        ("0", 0.0),
        ("-1", -1.0),
        ("120", 120.0),
    ],
)
def test_quarantine_seconds_config(raw, expected):
    assert config.parse_quarantine_seconds(raw) == expected


def test_startup_scan_is_bounded_with_several_stuck_files(setup, clock):
    inbox, _, _, stats_path, handled, make = setup
    for index in range(6):
        (inbox / f"stuck-{index}.ofx").write_bytes(STUCK)
    (inbox / "ready.ofx").write_bytes(COMPLETE)
    handler = make()  # default policy: 3 samples, 1 s apart, 30 s timeout

    handler.process_existing_files(inbox)

    # One quick look per file (3 samples, two 1 s waits), not 30 s each.
    assert clock.now == pytest.approx(7 * 2)
    assert handled == [str(inbox / "ready.ofx")]
    assert handler.deferred_count == 6
    assert json.loads(stats_path.read_text())["deferred"] == 6


def test_quick_startup_policy_takes_exactly_the_stable_samples(handler_module):
    policy = handler_module.quick_policy(
        readiness.StabilityPolicy(stable_samples=4, poll_seconds=2)
    )
    assert policy.stable_samples == 4
    assert policy.poll_seconds == 2
    # Overshooting sleeps still allow the final sample, but no extra wait.
    assert 6 <= policy.timeout_seconds < 8


def test_sweep_is_cheap_when_nothing_changed(setup, clock, monkeypatch):
    inbox, failed, _, _, handled, make = setup
    for index in range(3):
        (inbox / f"stuck-{index}.ofx").write_bytes(STUCK)
    handler = make()
    handler.process_existing_files(inbox)
    observed = []
    real_observe = readiness.observe_readiness

    def counting(*args, **kwargs):
        observed.append(args)
        return real_observe(*args, **kwargs)

    monkeypatch.setattr(readiness, "observe_readiness", counting)
    before = clock.now
    for _ in range(5):
        clock.now += 10
        handler.sweep_deferred()

    assert observed == []
    assert clock.now == before + 50  # no stability waits either
    assert failed_files(failed) == []
    assert handled == []


def test_sweep_forgets_deleted_deferred_file(setup, clock, monkeypatch):
    inbox, _, _, stats_path, _, make = setup
    path = inbox / "removed.ofx"
    path.write_bytes(STUCK)
    handler = make()
    handler.process_existing_files(inbox)
    path.unlink()

    handler.sweep_deferred()

    assert handler._states == {}
    assert json.loads(stats_path.read_text())["deferred"] == 0


def test_move_refuses_unexpected_identity(tmp_path):
    source = tmp_path / "in.ofx"
    source.write_bytes(STUCK)
    signature = readiness.snapshot(source)
    other = tmp_path / "in.ofx.part"
    other.write_bytes(STUCK)
    other.replace(source)

    with pytest.raises(file_helpers.ArchiveError):
        file_helpers.move(
            source, tmp_path / "failed" / "out.ofx", expected_identity=signature
        )
    assert source.read_bytes() == STUCK
    assert not (tmp_path / "failed" / "out.ofx").exists()


def test_intake_incomplete_is_a_safe_stats_code(tmp_path):
    assert is_safe_error_code(INTAKE_INCOMPLETE)
    path = tmp_path / "stats.json"
    path.write_text(json.dumps({"deferred": "lots"}))
    assert AppStats.load(str(path)).deferred == 0
    path.write_text(json.dumps({"deferred": 4}))
    assert AppStats.load(str(path)).deferred == 4
