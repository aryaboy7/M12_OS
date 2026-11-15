import unittest
from services.skills.timer_skill import TimerSkill

class TimerStatusVoiceTests(unittest.TestCase):
    def test_status_structured_command(self):
        self.assertEqual(TimerSkill._structured_timer_command('__M12_TIMER__:{"action":"status"}'), ("status", None))

    def test_start_seconds_unchanged(self):
        self.assertEqual(TimerSkill._structured_timer_command('__M12_TIMER__:{"action":"start","seconds":60}'), ("start", 60))

    def test_realtime_tool_reports_actual_answer(self):
        from services.realtime_voice_service import RealtimeVoiceService
        service = object.__new__(RealtimeVoiceService)
        service.on_local_request = lambda command: (True, "2 minutes 35 seconds remaining.")
        result = service._execute_control_timer_tool('{"action":"status"}')
        self.assertTrue(result["ok"])
        self.assertEqual(result["remaining_time"], "2 minutes 35 seconds remaining.")
