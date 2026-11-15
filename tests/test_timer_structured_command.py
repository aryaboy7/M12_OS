import unittest
from services.skills.timer_skill import TimerSkill

class StructuredTimerTests(unittest.TestCase):
    def test_one_minute(self):
        self.assertEqual(TimerSkill._structured_timer_command('__M12_TIMER__:{"action": "start", "seconds": 60}'), ('start', 60))
    def test_five_minutes(self):
        self.assertEqual(TimerSkill._structured_timer_command('__M12_TIMER__:{"action": "start", "seconds": 300}'), ('start', 300))
    def test_malformed(self):
        self.assertEqual(TimerSkill._structured_timer_command('__M12_TIMER__:{oops'), ('invalid', None))
    def test_spoken(self):
        self.assertIsNone(TimerSkill._structured_timer_command('set a timer for one minute'))
        self.assertEqual(TimerSkill._parse_duration('set a timer for one minute'), 60)
