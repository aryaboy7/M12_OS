"""Elapsed time and display shared by the stopwatch and local voice skill."""

import math
import time


def format_stopwatch(seconds: float) -> str:
    """Show total hours only after the first hour, without a midnight rollover."""
    if not math.isfinite(seconds) or seconds < 0:
        return "00:00.00"
    whole = int(seconds)
    hours, within_hour = divmod(whole, 3600)
    minutes, secs = divmod(within_hour, 60)
    # Truncate hundredths. Correct one float step (e.g. 0.29 * 100),
    # but never carry a fraction into a second that hasn't elapsed.
    ticks = math.nextafter(seconds * 100, math.inf)
    fraction = min(99, int(ticks) - whole * 100)
    prefix = f"{hours:02d}:" if hours else ""
    return f"{prefix}{minutes:02d}:{secs:02d}.{fraction:02d}"


class Stopwatch:
    """Rendering may stop while another screen is open. Timing continues."""

    def __init__(self, clock=time.monotonic_ns):
        self._clock = clock
        self.reset()

    @property
    def running(self):
        return self._started_ns is not None

    def _total_ns(self):
        started = self._started_ns
        if started is None:
            return self._saved_ns
        return self._saved_ns + max(0, self._clock() - started)

    @property
    def elapsed(self):
        return self._total_ns() / 1_000_000_000

    def start(self):
        if not self.running:
            self._started_ns = self._clock()

    def pause(self):
        self._saved_ns = self._total_ns()
        self._started_ns = None

    def reset(self):
        self._started_ns = None
        self._saved_ns = 0
