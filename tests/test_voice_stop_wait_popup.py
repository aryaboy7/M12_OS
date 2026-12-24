"""Stop Voice: nonblocking shutdown, visible wait, never restart on repeat tap."""
import ast
import queue
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]


class StopWaitTests(unittest.TestCase):
    def setUp(self):
        tasks, callbacks, widgets = [], [], []
        self.tasks, self.callbacks, self.widgets = tasks, callbacks, widgets
        class Widget:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)
                self.handlers = {}
                self.opened = False
                widgets.append(self)
            def bind(self, **handlers):
                self.handlers.update(handlers)
            def open(self):
                self.opened = True
            def dismiss(self):
                if not self.handlers.get("on_dismiss", lambda *_: False)(self):
                    self.opened = False
        class Thread:
            def __init__(self, target, **kwargs):
                self.target = target
            def start(self):
                tasks.append(self.target)
        path = ROOT / "screens/ai_screen.py"
        tree = ast.parse(path.read_text())
        node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "AIScreen")
        ns = dict(Screen=object, queue=queue, Label=Widget, Popup=Widget,
                  font=lambda x:x, height=lambda x:x,
                  threading=SimpleNamespace(Thread=Thread),
                  Clock=SimpleNamespace(schedule_once=lambda cb, delay: callbacks.append(cb)))
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), ns)
        cls = ns["AIScreen"]
        self.s = s = cls.__new__(cls)
        for flag in ("realtime_voice_active","realtime_voice_connecting",
                     "realtime_typed_request_active","continuous_voice","voice_is_busy",
                     "speech_is_busy","control_mode","ai_is_busy","realtime_answer_active"):
            setattr(s, flag, False)
        s.realtime_voice_active = True
        s._voice_generation = 7
        s._voice_stopping = False
        s._voice_stop_popup = None
        s.realtime_voice_service = self.service = Mock()
        self.service.stop.return_value = True
        s.voice_service = self.local = Mock()
        s.speech_queue = queue.Queue()
        s.speech_queue.put("old audio")
        self.old_queue = s.speech_queue
        for attr in ("voice_btn","send_btn","clear_btn","copy_btn","back_btn",
                     "mode_btn","language_btn","voice_status"):
            setattr(s, attr, SimpleNamespace(text="", disabled=False))
        s._refresh_photo_controls = Mock()
        s._hide_music_recording_popup = Mock()
        s._hide_web_search_popup = Mock()
        s.start_realtime_voice = Mock()
        s.start_control_voice_input = Mock()

    def press(self):
        self.s.start_voice_input(self.s.voice_btn)

    def test_wait_visible_before_slow_shutdown_and_double_tap_blocked(self):
        self.press()
        s = self.s
        self.assertTrue(s._voice_stopping)
        self.assertTrue(s._voice_stop_popup.opened)
        self.assertIn("please wait", s.voice_status.text)
        self.assertTrue(s.voice_btn.disabled)
        self.assertTrue(s.send_btn.disabled)
        self.assertEqual(s._voice_generation, 8)
        self.assertIsNone(s.realtime_voice_service)
        self.assertIsNone(self.old_queue.get_nowait())
        self.service.stop.assert_not_called()
        self.press()
        s.start_voice_input()
        s.set_controls_enabled(True)
        self.assertTrue(s.voice_btn.disabled)
        self.assertEqual(len(self.tasks), 1)
        with self.assertRaisesRegex(RuntimeError, "still stopping"):
            s._get_realtime_service()
        s._voice_stop_popup.dismiss()
        self.assertTrue(s._voice_stop_popup.opened)
        self.tasks.pop()()
        self.service.stop.assert_called_once_with(permanent=True)
        self.local.cancel_pending.assert_called_once()
        self.assertTrue(s._voice_stopping)
        self.press()
        self.callbacks.pop()(0)
        self.assertFalse(s._voice_stopping)
        self.assertIsNone(s._voice_stop_popup)
        self.assertFalse(s.voice_btn.disabled)
        self.assertEqual(s.voice_btn.text, "Voice")
        s.start_realtime_voice.assert_not_called()
        self.press()
        s.start_realtime_voice.assert_called_once()

    def test_stop_error_closes_wait_popup_and_reports_error(self):
        self.service.stop.side_effect = RuntimeError("example shutdown error")
        self.press()
        self.tasks.pop()()
        self.callbacks.pop()(0)
        self.assertFalse(self.s._voice_stopping)
        self.assertIsNone(self.s._voice_stop_popup)
        self.assertIn("Realtime stop error", self.s.voice_status.text)
        self.assertFalse(self.s.voice_btn.disabled)


if __name__ == "__main__":
    unittest.main()
