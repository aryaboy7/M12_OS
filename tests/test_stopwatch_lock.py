"""M12-008: simulate Android sleep without sleeping or opening a Kivy window."""
import ast
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

from services.skills.stopwatch_skill import StopwatchSkill
from utils.stopwatch import Stopwatch, format_stopwatch


SECOND = 1_000_000_000


class AndroidLockTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = self.root / 'm12-stopwatch-v1.json'
        self.boot = 8
        self.ns = SECOND * 15000
        self.uptime = SECOND * 5000
        activity = SimpleNamespace(
            getContentResolver=lambda: 'resolver',
            getNoBackupFilesDir=lambda: SimpleNamespace(getAbsolutePath=lambda: str(self.root)),
        )
        self.classes = {
            'android.os.SystemClock': SimpleNamespace(elapsedRealtimeNanos=lambda: self.ns),
            'org.kivy.android.PythonActivity': SimpleNamespace(mActivity=activity),
            'android.provider.Settings$Global': SimpleNamespace(getInt=self.get_boot),
        }
        java = SimpleNamespace(autoclass=self.classes.__getitem__)
        for ctx in [patch.dict('sys.modules', {'jnius': java}),
                    patch('time.monotonic_ns', side_effect=lambda: self.uptime)]:
            ctx.start()
            self.addCleanup(ctx.stop)

    def get_boot(self, resolver, key, default):
        self.assertEqual((resolver, key, default), ('resolver', 'boot_count', -1))
        return self.boot

    def awake(self, seconds):
        self.ns += round(seconds * SECOND)
        self.uptime += round(seconds * SECOND)

    def sleep_locked(self, seconds):
        # Android deep sleep advances elapsedRealtimeNanos, not uptime.
        self.ns += round(seconds * SECOND)

    def test_lock_and_unlock_include_sleep_and_voice_agrees(self):
        watch = Stopwatch.for_android()
        watch.start()
        self.awake(10)
        self.sleep_locked(60)
        self.assertTrue(watch.running)
        self.assertEqual(watch.elapsed, 70)
        ctx = SimpleNamespace(get_screen=lambda name: watch)
        self.assertEqual(StopwatchSkill().handle('stopwatch status', ctx).answer,
                         'The stopwatch shows 01:10.00.')
        watch.start()
        self.awake(1)
        self.sleep_locked(2)
        self.assertEqual(watch.elapsed, 73)

    def test_process_recreation_while_locked_and_hour_rollover(self):
        watch = Stopwatch.for_android()
        watch.start()
        self.awake(3599.99)
        self.assertEqual(format_stopwatch(watch.elapsed), '59:59.99')
        self.sleep_locked(0.01)
        restored = Stopwatch.for_android()
        self.assertTrue(restored.running)
        self.assertEqual(format_stopwatch(restored.elapsed), '01:00:00.00')
        self.sleep_locked(1800)
        self.assertEqual(Stopwatch.for_android().elapsed, 5400)
        self.assertEqual(restored.elapsed, 5400)

    def test_user_pause_resume_and_reset_survive_lock_and_recreation(self):
        watch = Stopwatch.for_android()
        watch.start()
        self.awake(6.25)
        watch.pause()
        self.sleep_locked(300)
        watch = Stopwatch.for_android()
        self.assertFalse(watch.running)
        self.assertEqual(watch.elapsed, 6.25)
        watch.start()
        self.sleep_locked(11)
        watch = Stopwatch.for_android()
        self.assertEqual(watch.elapsed, 17.25)
        watch.reset()
        self.sleep_locked(80)
        self.assertFalse(self.state.exists())
        restored = Stopwatch.for_android()
        self.assertFalse(restored.running)
        self.assertEqual(restored.elapsed, 0)

    def test_reboot_or_bad_state_never_resumes_a_stale_run(self):
        watch = Stopwatch.for_android()
        watch.start()
        self.boot += 1
        self.sleep_locked(300)
        self.assertFalse(Stopwatch.for_android().running)
        for raw in (b'{', b'0' * 257, b'[9,0,-1]', b'[9,-1,10]', b'[9,0,true]',
                    b'[9,0,9000000000000000]', b'[9,100,20]', b'[9,2]', b'null'):
            self.state.write_bytes(raw)
            restored = Stopwatch.for_android()
            self.assertFalse(restored.running)
            self.assertEqual(restored.elapsed, 0)

    def test_private_timing_only_no_writes_during_display_updates(self):
        watch = Stopwatch.for_android()
        watch.start()
        self.assertEqual(json.loads(self.state.read_text()), [self.boot, 0, self.ns])
        self.assertEqual(self.state.stat().st_mode & 0o077, 0)
        with patch('utils.stopwatch.os.replace') as writes:
            for _ in range(100):
                self.awake(0.05)
                format_stopwatch(watch.elapsed)
            self.assertEqual(watch.elapsed, 5)
            writes.assert_not_called()

    def test_missing_boot_counter_keeps_live_sleep_aware_timing(self):
        self.boot = -1
        watch = Stopwatch.for_android()
        watch.start()
        self.sleep_locked(90)
        self.assertEqual(watch.elapsed, 90)
        self.assertFalse(self.state.exists())

    def test_storage_failure_does_not_freeze_or_restart_stopped_watch(self):
        watch = Stopwatch.for_android()
        watch.start()
        self.sleep_locked(15)
        with patch('utils.stopwatch.os.replace', side_effect=OSError('disk full')):
            watch.pause()
        self.sleep_locked(600)
        self.assertFalse(watch.running)
        self.assertEqual(watch.elapsed, 15)
        self.assertFalse(Stopwatch.for_android().running)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_clock_only_without_android_activity(self):
        del self.classes['org.kivy.android.PythonActivity']
        watch = Stopwatch.for_android()
        watch.start()
        self.sleep_locked(71)
        self.assertEqual(watch.elapsed, 71)

    def test_no_java_bridge_falls_back_to_boot_clock(self):
        del self.classes['android.os.SystemClock']
        with patch('time.CLOCK_BOOTTIME', 7, create=True), \
             patch('time.clock_gettime_ns', side_effect=lambda c: self.ns, create=True):
            watch = Stopwatch.for_android()
            watch.start()
            self.sleep_locked(83)
            self.assertEqual(watch.elapsed, 83)

    def test_resume_only_refreshes_visible_android_stopwatch(self):
        # Test the real callbacks apart from Kivy's window and hardware initialization.
        root = Path(__file__).resolve().parents[1]
        def callback(name, class_name, method, **scope):
            tree = ast.parse((root / name).read_text(encoding='utf-8'))
            cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
            fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method)
            exec(compile(ast.Module(body=[fn], type_ignores=[]), name, 'exec'), scope)
            return scope[method]

        clock = Mock()
        screen = SimpleNamespace(start_btn=SimpleNamespace(), update=Mock(), running=True)
        refresh = callback('screens/stopwatch_screen.py', 'StopwatchScreen', 'resume_display', Clock=clock)
        screen.resume_display = lambda: refresh(screen)
        manager = SimpleNamespace(current='stopwatch', get_screen=lambda key: screen)
        app = SimpleNamespace(screen_manager=manager)
        resume = callback('main.py', 'M12OS', 'on_resume', platform='android')
        resume(app)
        self.assertEqual(screen.start_btn.text, 'Stop')
        screen.update.assert_called_once_with(0)
        clock.unschedule.assert_called_once_with(screen.update)
        clock.schedule_interval.assert_called_once_with(screen.update, 0.05)
        screen.running = False
        resume(app)
        self.assertEqual(screen.start_btn.text, 'Start')
        callback('main.py', 'M12OS', 'on_resume', platform='linux')(app)
        manager.current = 'home'
        resume(app)
        resume(SimpleNamespace(screen_manager=None))
        self.assertEqual(screen.update.call_count, 2)
