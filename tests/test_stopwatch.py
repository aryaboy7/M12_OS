"""M12-007. Exercise hour rollover without waiting for a wall clock."""
import math
from types import SimpleNamespace
import unittest

from services.skills.stopwatch_skill import StopwatchSkill
from utils.stopwatch import Stopwatch, format_stopwatch


class StopwatchTests(unittest.TestCase):
    def test_hour_boundary_never_shows_sixty_seconds(self):
        for elapsed, expected in [
            (-1, "00:00.00"), (0, "00:00.00"), (0.29, "00:00.29"),
            (59.999, "00:59.99"), (60, "01:00.00"),
            (3599.99, "59:59.99"), (3599.999, "59:59.99"),
            (math.nextafter(3600, 0), "59:59.99"),
            (3600, "01:00:00.00"), (3600.01, "01:00:00.01"),
            (5400, "01:30:00.00"), (7199.999, "01:59:59.99"),
            (7200, "02:00:00.00"), (86400, "24:00:00.00"),
            (360061.25, "100:01:01.25"),
        ]:
            with self.subTest(elapsed=elapsed):
                self.assertEqual(format_stopwatch(elapsed), expected)
                self.assertEqual(StopwatchSkill._format_elapsed(elapsed), expected)

    def test_running_without_frame_updates_and_pause_resume(self):
        now = 0
        watch = Stopwatch(lambda: now)
        watch.start()
        now = 3_599_500_000_000
        watch.start()  # A repeated voice instruction must keep the start time.
        watch.pause()
        now += 2_000_000_000_000
        watch.pause()
        self.assertEqual(format_stopwatch(watch.elapsed), "59:59.50")
        watch.start()
        now += 500_000_000
        self.assertEqual(format_stopwatch(watch.elapsed), "01:00:00.00")
        now += 1_800_000_000_000
        self.assertEqual(format_stopwatch(watch.elapsed), "01:30:00.00")
        self.assertTrue(watch.running)
        watch.reset()
        self.assertFalse(watch.running)
        self.assertEqual(format_stopwatch(watch.elapsed), "00:00.00")

    def test_voice_answers_follow_the_live_stopwatch_away_from_screen(self):
        now = 0
        watch = Stopwatch(lambda: now)
        context = SimpleNamespace(get_screen=lambda name: watch)
        skill = StopwatchSkill()
        watch.start()
        now = 3_599_999_000_000
        answer = skill.handle("stopwatch status", context)
        self.assertEqual(answer.answer, "The stopwatch shows 59:59.99.")
        now = 5_400_000_000_000
        answer = skill.handle("сколько на секундомере", context)
        self.assertEqual(answer.answer, "На секундомере 01:30:00.00.")
        self.assertEqual(answer.data["elapsed_seconds"], 5400.0)

    def test_fallback_reads_legacy_minute_and_new_hour_labels(self):
        for label, expected in [
            ("59:59.99", 3599.99), ("120:00.00", 7200),
            ("01:30:00.00", 5400), ("100:01:01.25", 360061.25)
        ]:
            screen = SimpleNamespace(time_label=SimpleNamespace(text=label))
            self.assertAlmostEqual(StopwatchSkill._elapsed_seconds(screen), expected)
