"""Regression tests for Clock alarm date filtering (no Kivy dependency)."""
import ast
from datetime import datetime
from pathlib import Path
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "utils" / "alarm_notifier.py"


def load_should_ring_today():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "AlarmNotifier")
    method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "should_ring_today")
    isolated = ast.Module(body=[method], type_ignores=[])
    ast.fix_missing_locations(isolated)
    namespace = {"datetime": datetime, "DAY_NAMES": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]}
    exec(compile(isolated, str(SOURCE), "exec"), namespace)
    return namespace["should_ring_today"]


class AlarmDateFilterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.filter = staticmethod(load_should_ring_today())

    def check_alarm(self, alarm, date):
        return self.filter(None, {"enabled": True, **alarm}, datetime.fromisoformat(date))

    def test_august_birthdays_do_not_ring_in_november(self):
        for day in (22, 25):
            alarm = {"repeat_mode": "yearly", "yearly_month": 8, "yearly_day": day}
            self.assertFalse(self.check_alarm(alarm, "2026-11-15T10:30:00"))
            self.assertTrue(self.check_alarm(alarm, f"2027-08-{day:02d}T10:30:00"))

    def test_invalid_yearly_date_does_not_ring(self):
        self.assertFalse(self.check_alarm({"repeat_mode": "yearly", "yearly_month": "bad", "yearly_day": 1}, "2026-11-15"))

    def test_daily_and_weekdays(self):
        self.assertTrue(self.check_alarm({"repeat_mode": "every_day"}, "2026-11-15"))
        self.assertTrue(self.check_alarm({"repeat_mode": "days", "days": ["Sun"]}, "2026-11-15"))
        self.assertFalse(self.check_alarm({"repeat_mode": "days", "days": ["Mon"]}, "2026-11-15"))

    def test_one_time_dates(self):
        alarm = {"repeat_mode": "once", "date": "2026-12-12"}
        self.assertFalse(self.check_alarm(alarm, "2026-11-15"))
        self.assertTrue(self.check_alarm(alarm, "2026-12-12"))
        self.assertTrue(self.check_alarm({"repeat_mode": "once", "date": ""}, "2026-11-15"))

    def test_disabled_expired_unknown(self):
        self.assertFalse(self.filter(None, {"enabled": False, "repeat_mode": "every_day"}, datetime(2026, 11, 15)))
        self.assertFalse(self.check_alarm({"repeat_mode": "every_day", "until_date": "2026-11-14"}, "2026-11-15"))
        self.assertFalse(self.check_alarm({"repeat_mode": "unexpected"}, "2026-11-15"))


if __name__ == "__main__":
    unittest.main()
