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

    def make(**kwargs):
        # No quarantine_seconds unless a test passes one: the handler default
        # (report-only) applies, as it does for the worker by default.
        return handler_module.OFXHandler(
            handled.append,
            inbox,
            failed_dir=str(failed),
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


def test_opt_in_quarantine_moves_stuck_file_without_processing_it(setup, clock, capsys):
    inbox, failed, stats, stats_path, handled, make = setup
    path = inbox / "private-export.ofx"
    path.write_bytes(STUCK)
    handler = make(quarantine_seconds=QUIET)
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

    # Quarantine never calls process_file, so nothing is parsed or sent.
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


def test_opt_in_quarantine_restarts_quiet_period_on_change(setup, clock):
    inbox, failed, _, _, handled, make = setup
    path = inbox / "slow.ofx"
    path.write_bytes(STUCK)
    handler = make(quarantine_seconds=QUIET)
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
    assert handled == []  # quarantined, never handed to process_file


@pytest.mark.parametrize("quarantine_seconds", [None, QUIET])
def test_sweep_processes_changed_statement_that_became_ready(
    setup, clock, quarantine_seconds
):
    inbox, failed, _, _, handled, make = setup
    path = inbox / "finished-late.ofx"
    path.write_bytes(STUCK)
    kwargs = {} if quarantine_seconds is None else {"quarantine_seconds": QUIET}
    handler = make(**kwargs)
    handler.process_existing_files(inbox)
    assert handled == []

    # Past the quiet period, but the file changed: the sweep re-observes it
    # and, now complete, hands it to process_file instead of quarantining it.
    clock.now += QUIET * 2
    path.write_bytes(COMPLETE)
    handler.sweep_deferred()

    assert handled == [str(path)]
    assert failed_files(failed) == []
    assert handler.deferred_count == 0


def test_file_swapped_just_before_move_is_not_quarantined(
    setup, clock, handler_module, monkeypatch
):
    inbox, failed, stats, _, handled, make = setup
    path = inbox / "swapped.ofx"
    path.write_bytes(STUCK)
    handler = make(quarantine_seconds=QUIET)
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


@pytest.mark.parametrize(
    "quarantine_seconds",
    [None, config.parse_quarantine_seconds(None), 0, -5],
)
def test_quarantine_off_by_default_and_when_not_positive(
    setup, clock, quarantine_seconds
):
    inbox, failed, _, _, handled, make = setup
    path = inbox / "kept.ofx"
    path.write_bytes(STUCK)
    kwargs = (
        {} if quarantine_seconds is None else {"quarantine_seconds": quarantine_seconds}
    )
    handler = make(**kwargs)
    assert not handler.quarantine_enabled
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
        (None, 0.0),
        ("", 0.0),
        ("  ", 0.0),
        ("soon", 0.0),
        ("nan", 0.0),
        ("inf", 0.0),
        ("-inf", 0.0),
        ("0", 0.0),
        ("-1", 0.0),
        ("120", 120.0),
    ],
)
def test_quarantine_seconds_config_defaults_to_report_only(raw, expected):
    assert config.parse_quarantine_seconds(raw) == expected
    assert config.DEFAULT_INTAKE_QUARANTINE_SECONDS == 0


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


def test_paused_writer_on_final_name_is_never_moved_by_default(setup, clock):
    """A producer writing to the final name pauses, then resumes (#79 review).

    With the default (report-only) config the partial file must stay in the
    inbox however long the pause, and be processed once it is complete.
    """
    inbox, failed, stats, stats_path, handled, make = setup
    path = inbox / "paused-writer.ofx"
    head, tail = COMPLETE[:12], COMPLETE[12:]
    handler = make()

    with path.open("wb") as writer:
        writer.write(head)
        writer.flush()
        handler.process_existing_files(inbox)
        assert handler.deferred_count == 1

        # Unchanged for far longer than the former 600 s quiet period.
        for _ in range(100):
            clock.now += QUIET
            handler.sweep_deferred()
            assert path.read_bytes() == head
        assert failed_files(failed) == []
        assert handled == []
        assert json.loads(stats_path.read_text())["deferred"] == 1

        writer.write(tail)

    handler.sweep_deferred()

    assert handled == [str(path)]
    assert path.read_bytes() == COMPLETE
    assert failed_files(failed) == []
    assert stats.metrics.failed == 0
    assert handler.deferred_count == 0


def test_default_logs_omit_names_and_contents(
    setup, clock, handler_module, monkeypatch, capsys
):
    """defer, quarantine and archive-failure lines carry only labels and codes."""
    monkeypatch.delenv("LOG_SENSITIVE", raising=False)
    inbox, failed, _, _, handled, make = setup
    secret = b"<NAME>Jane Doe Private Payee 98765"
    stuck_name = "Jane Doe checking 2026-01.ofx"
    failing_name = "John Roe savings 2026-02.ofx"
    stuck = inbox / stuck_name
    failing = inbox / failing_name
    stuck.write_bytes(STUCK + secret)
    failing.write_bytes(STUCK + secret)
    handler = make(quarantine_seconds=QUIET)
    handler.process_existing_files(inbox)
    real_move = handler_module.move

    def move(source, target, **kwargs):
        if Path(source).name == failing_name:
            # Exception text that would leak if logged verbatim.
            raise file_helpers.ArchiveError(f"{failing_name}: {secret.decode()}")
        return real_move(source, target, **kwargs)

    monkeypatch.setattr(handler_module, "move", move)
    clock.now += QUIET
    handler.sweep_deferred()

    assert not stuck.exists()
    assert failing.exists()
    assert handled == []
    out = capsys.readouterr()
    logged = out.out + out.err
    assert f"intake.deferred file={file_label(stuck_name)}" in logged
    assert f"intake.deferred file={file_label(failing_name)}" in logged
    assert f"intake.quarantined file={file_label(stuck_name)}" in logged
    assert f"file.archive_failed file={file_label(failing_name)}" in logged
    assert "[SENSITIVE]" not in logged
    for private in (
        stuck_name,
        failing_name,
        "Jane Doe",
        "John Roe",
        "Private Payee",
        "TRNAMT",
        "-5.12",
        "<OFX>",
    ):
        assert private not in logged
