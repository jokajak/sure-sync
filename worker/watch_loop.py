"""The worker's idle loop: wait for watcher events, sweep deferred files."""

import time

from core.helpers.logger import log

TICK_SECONDS = 1


def sweep_if_due(handler, next_sweep, *, monotonic=None):
    """Sweep deferred files if ``next_sweep`` has passed; return the next deadline.

    Stuck statements produce no filesystem events, so they are re-checked
    periodically. A failing sweep is logged with its exception type only and
    never stops the worker.
    """
    monotonic = monotonic or time.monotonic
    if monotonic() < next_sweep:
        return next_sweep
    try:
        handler.sweep_deferred()
    except Exception as error:
        log(f"intake.sweep_failed error={type(error).__name__}")
    return monotonic() + handler.sweep_interval_seconds


def run_watch_loop(handler, *, sleep=None, monotonic=None, should_stop=None):
    """Sleep in one-second ticks, sweeping deferred files on their interval.

    Runs until ``should_stop()`` returns true (never, by default) or an
    exception such as ``KeyboardInterrupt`` escapes ``sleep``. ``sleep`` and
    ``monotonic`` are looked up at call time so tests can patch ``time``.
    """
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    next_sweep = monotonic() + handler.sweep_interval_seconds
    while not (should_stop and should_stop()):
        sleep(TICK_SECONDS)
        next_sweep = sweep_if_due(handler, next_sweep, monotonic=monotonic)
