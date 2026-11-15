"""Static regression checks for the Android receiver date guard.

Android runtime tests still require a device or emulator.
"""
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "android_src/com/m12os/m12os/ClockAlarmReceiver.java"


def test_date_guard_runs_before_ringing():
    code = SOURCE.read_text(encoding="utf-8")
    receiver = code.split("public void onReceive(", 1)[1].split("private boolean isValidRingDate", 1)[0]
    assert receiver.index("if (!isValidRingDate(intent))") < receiver.index("playAlarm(context)")
    assert receiver.index("if (!isValidRingDate(intent))") < receiver.index("postNotification(context, intent)")


def test_yearly_month_and_day_checked():
    code = SOURCE.read_text(encoding="utf-8")
    guard = code.split("private boolean isValidRingDate(", 1)[1].split("private void acquireWakeLock", 1)[0]
    assert '"yearly".equals(repeatMode)' in guard
    assert '"yearly_month"' in guard
    assert '"yearly_day"' in guard
    assert 'today.get(Calendar.MONTH) + 1' in guard
    assert 'today.get(Calendar.DAY_OF_MONTH)' in guard


def test_daily_weekly_stop_and_repeat_paths_retained():
    code = SOURCE.read_text(encoding="utf-8")
    assert 'ACTION_STOP.equals(action)' in code
    assert 'stopAlarm(context)' in code
    assert 'scheduleNextRepeat(context, intent)' in code
    assert '"days".equals(repeatMode)' in code
    assert '"every_day".equals(repeatMode)' in code
    assert 'dayIsAllowed(today, intent.getStringExtra("days"))' in code
