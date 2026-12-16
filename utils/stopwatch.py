"""Elapsed time and display shared by the stopwatch and local voice skill."""

import json
import logging
import math
import os
from pathlib import Path
import tempfile
import time


_log = logging.getLogger("M12_OS")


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
    """The display can sleep. Only a user action changes the time anchors."""

    def __init__(self, clock=time.monotonic_ns, *, state_path=None, boot=None):
        self._clock = clock
        self._saved_ns = 0
        self._started_ns = None
        self._boot = boot
        self._path = state_path if type(boot) is int and boot >= 0 else None
        if self._path is not None:
            self._restore()

    @classmethod
    def for_android(cls):
        """Read time since boot including deep sleep, without keeping the CPU awake."""
        try:
            from jnius import autoclass
            clock = autoclass("android.os.SystemClock").elapsedRealtimeNanos
            clock()  # Pick one clock before starting. Do not switch mid-run.
        except Exception:
            try:
                clock_id = time.CLOCK_BOOTTIME
                time.clock_gettime_ns(clock_id)
            except (AttributeError, OSError, ValueError):
                _log.warning("Stopwatch: sleep-aware clock unavailable")
                return cls()
            return cls(lambda: time.clock_gettime_ns(clock_id))

        # Same-boot recovery when Android reclaims the background process.
        # Keep timestamps outside app data, APK backups and cloud restores.
        try:
            activity = autoclass("org.kivy.android.PythonActivity").mActivity
            settings = autoclass("android.provider.Settings$Global")
            boot = settings.getInt(activity.getContentResolver(), "boot_count", -1)
            folder = Path(str(activity.getNoBackupFilesDir().getAbsolutePath()))
            if boot < 0 or not folder.is_absolute():
                raise ValueError("Unavailable boot counter or private folder")
        except Exception:
            _log.warning("Stopwatch: same-boot recovery unavailable")
            return cls(clock)
        return cls(clock, state_path=folder / "m12-stopwatch-v1.json", boot=boot)

    def _restore(self):
        try:
            with self._path.open("rb") as stream:
                raw = stream.read(257)
            if len(raw) > 256:
                return
            data = json.loads(raw)
            if not isinstance(data, list) or len(data) != 3:
                return
            boot, saved, started = data
            if type(boot) is not int or boot != self._boot:
                return
            now = self._clock()
            if type(saved) is not int or not 0 <= saved <= now:
                return
            if started is not None and (type(started) is not int or not saved <= started <= now):
                return
            self._saved_ns, self._started_ns = saved, started
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            _log.warning("Stopwatch: ignoring unreadable state")

    def _persist(self):
        # Record the anchor on transitions only, never on a display tick.
        if self._path is None:
            return
        temp = None
        try:
            if not self.running and not self._saved_ns:
                self._path.unlink(missing_ok=True)
                return
            with tempfile.NamedTemporaryFile(mode="w", dir=self._path.parent,
                                             prefix=".m12-stopwatch-", delete=False) as f:
                temp = Path(f.name)
                json.dump([self._boot, self._saved_ns, self._started_ns], f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, self._path)
        except OSError:
            # Avoid restoring a stale running watch after a failed Stop/Reset.
            _log.warning("Stopwatch: unable to save state")
            for item in (temp, self._path):
                if item is not None:
                    try:
                        item.unlink(missing_ok=True)
                    except OSError:
                        pass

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
            self._persist()

    def pause(self):
        if self.running:
            self._saved_ns = self._total_ns()
            self._started_ns = None
            self._persist()

    def reset(self):
        self._started_ns = None
        self._saved_ns = 0
        self._persist()
