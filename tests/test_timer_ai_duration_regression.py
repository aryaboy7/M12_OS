"""Regression tests for AI Timer duration and stale wheel-selection state."""
import unittest
from services.skills.timer_skill import TimerSkill


class Wheel:
    def __init__(self, value=0):
        self.value = value

    def update_labels(self):
        pass


class Screen:
    def __init__(self):
        self.hours_wheel = Wheel(1)
        self.minutes_wheel = Wheel(0)
        self.seconds_wheel = Wheel(0)
        self.remaining = 3600
        self.original_seconds = 3600
        self.running = True
        self._selection_changed = True
        self.displayed = None

    def stop(self, instance):
        self.running = False

    def update_display(self):
        self.displayed = self.remaining

    def start(self, instance):
        # Mirrors TimerScreen.start's duration-selection behavior.
        if self._selection_changed or self.remaining <= 0:
            self.remaining = (
                self.hours_wheel.value * 3600
                + self.minutes_wheel.value * 60
                + self.seconds_wheel.value
            )
            self.original_seconds = self.remaining
        if self.remaining <= 0:
            return
        self._selection_changed = False
        self.running = True
        self.update_display()


class TimerAIDurationTests(unittest.TestCase):
    def test_one_minute_parser(self):
        self.assertEqual(TimerSkill._parse_duration('set a timer for one minute'), 60)
        self.assertEqual(TimerSkill._parse_duration('set a timer for 1 minute'), 60)

    def test_ai_replaces_old_one_hour_timer(self):
        screen = Screen()
        self.assertTrue(TimerSkill._set_timer(screen, 60))
        self.assertEqual(screen.remaining, 60)
        self.assertEqual(screen.original_seconds, 60)
        self.assertEqual(screen.displayed, 60)
        self.assertEqual((screen.hours_wheel.value, screen.minutes_wheel.value, screen.seconds_wheel.value), (0, 1, 0))
        self.assertFalse(screen._selection_changed)

    def test_ai_sets_ninety_seconds(self):
        screen = Screen()
        self.assertTrue(TimerSkill._set_timer(screen, 90))
        self.assertEqual(screen.remaining, 90)
        self.assertEqual((screen.hours_wheel.value, screen.minutes_wheel.value, screen.seconds_wheel.value), (0, 1, 30))


if __name__ == '__main__':
    unittest.main()
