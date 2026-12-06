"""The worker's main loop sweeps deferred statements on its interval (#79)."""

import time
from importlib import import_module

import pytest
from test_ingest_regressions import ingest_setup as ingest_setup
from test_ingest_regressions import map_account, start_worker, statement

from core import config
from worker import watch_loop


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class RecordingHandler:
    def __init__(self, clock, interval=5.0, failures=0):
        self.clock = clock
        self.sweep_interval_seconds = interval
        self.failures = failures
        self.sweeps = []

    def sweep_deferred(self):
        self.sweeps.append(self.clock.now)
        if self.failures:
            self.failures -= 1
            raise RuntimeError("private-statement.ofx <NAME>Jane Doe")


def run_for(handler, clock, ticks):
    remaining = iter(range(ticks + 1))
    watch_loop.run_watch_loop(
        handler,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        should_stop=lambda: next(remaining) == ticks,
    )


def test_loop_sweeps_on_interval_not_before():
    clock = FakeClock()
    handler = RecordingHandler(clock, interval=5.0)

    run_for(handler, clock, 4)
    assert handler.sweeps == []

    clock2 = FakeClock()
    handler = RecordingHandler(clock2, interval=5.0)
    run_for(handler, clock2, 12)
    assert clock2.now == 12
    assert handler.sweeps == [5.0, 10.0]


def test_loop_logs_failed_sweep_and_keeps_running(capsys):
    clock = FakeClock()
    handler = RecordingHandler(clock, interval=3.0, failures=1)

    run_for(handler, clock, 10)

    assert handler.sweeps == [3.0, 6.0, 9.0]
    out = capsys.readouterr()
    logged = out.out + out.err
    assert logged.count("intake.sweep_failed error=RuntimeError") == 1
    assert "private-statement" not in logged
    assert "Jane Doe" not in logged


def test_loop_stops_on_keyboard_interrupt_from_sleep():
    clock = FakeClock()
    handler = RecordingHandler(clock, interval=1.0)

    def sleep(seconds):
        if clock.now >= 3:
            raise KeyboardInterrupt
        clock.sleep(seconds)

    with pytest.raises(KeyboardInterrupt):
        watch_loop.run_watch_loop(handler, sleep=sleep, monotonic=clock.monotonic)
    assert handler.sweeps == [1.0, 2.0, 3.0]


def test_sweep_if_due_returns_next_deadline():
    clock = FakeClock()
    handler = RecordingHandler(clock, interval=7.0)
    clock.now = 4.0

    assert watch_loop.sweep_if_due(handler, 5.0, monotonic=clock.monotonic) == 5.0
    assert handler.sweeps == []
    clock.now = 5.0
    assert watch_loop.sweep_if_due(handler, 5.0, monotonic=clock.monotonic) == 12.0
    assert handler.sweeps == [5.0]


@pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
def test_worker_main_loop_sweep_processes_statement_completed_later(
    ingest_setup, monkeypatch, tmp_path
):
    """Run worker/main.py: a deferred file completed later is found by the sweep.

    Default (report-only) config: the partial file stays in the inbox, and is
    only sent to Sure once complete and the loop's next sweep runs.
    """
    consume, data, sure, dashboard = ingest_setup
    monkeypatch.delenv("INTAKE_QUARANTINE_SECONDS", raising=False)
    monkeypatch.setattr(
        config, "INTAKE_QUARANTINE_SECONDS", config.parse_quarantine_seconds(None)
    )
    with dashboard() as client:
        map_account(client)

    template = tmp_path / "template.OFX"
    statement(template, ("purchase-1", 5, "DEBIT", "-12.34", "Example Cafe"))
    complete = template.read_bytes()
    partial = complete[: complete.rindex(b"</OFX>")]
    source = consume / "statement.OFX"
    source.write_bytes(partial)

    clock = FakeClock()
    delivered_at = []
    completed_at = 3

    def tick(seconds):
        clock.sleep(seconds)
        if clock.now == completed_at:
            source.write_bytes(complete)
        if sure.delivered and not delivered_at:
            delivered_at.append(clock.now)
        if clock.now >= 90:
            raise KeyboardInterrupt

    readiness = import_module("worker.handlers.intake_readiness")
    with monkeypatch.context() as patch:
        patch.setattr(readiness, "monotonic", clock.monotonic)
        patch.setattr(readiness, "sleep", clock.sleep)
        patch.setattr(time, "monotonic", clock.monotonic)
        patch.setattr(time, "sleep", tick)
        start_worker()

    # Not delivered at startup nor when completed: only at the first sweep,
    # 30 s after the startup scan (two 1 s readiness waits).
    assert len(sure.delivered) == 1
    assert delivered_at
    assert delivered_at[0] >= 30 > completed_at
    assert not source.exists()
    assert len(list((consume / "processed").rglob("*.OFX"))) == 1
    assert not list((consume / "failed").rglob("*.OFX"))
