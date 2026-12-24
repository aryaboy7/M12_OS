"""M12-010 still-camera fallback: headless, no hardware or network."""
import ast
from pathlib import Path
import threading
import sys
import types
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


class DirectCameraTests(unittest.TestCase):
    def setUp(self):
        path = ROOT / "screens/ai_screen.py"
        tree = ast.parse(path.read_text())
        node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "AIScreen")
        self.devices = Mock(return_value=[Path("/dev/video0"), Path("/dev/video1")])
        ns = dict(Screen=object, platform="linux", threading=threading,
                  linux_camera_devices=self.devices)
        self.ns = ns
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), ns)
        cls = ns["AIScreen"]
        s = self.s = cls.__new__(cls)
        for flag in ("_photo_selecting", "_photo_sending", "_photo_disposed",
                     "control_mode", "realtime_voice_connecting",
                     "realtime_typed_request_active", "ai_is_busy", "voice_is_busy",
                     "speech_is_busy", "realtime_answer_active", "continuous_voice"):
            setattr(s, flag, False)
        s._photo_picker = None
        s._pending_photo = None
        s._linux_camera_device = None
        s._linux_camera_cancel = None
        s.realtime_voice_service = None
        for name in ("camera_btn", "voice_btn", "send_btn", "voice_status"):
            setattr(s, name, SimpleNamespace(text="", disabled=False))
        # Live preview is now the normal entry point. Exercise the existing
        # one-click backend as the explicit still-camera fallback.
        s._open_linux_live_camera = s._open_linux_still_camera
        s._run_linux_camera_capture = Mock()
        s._open_linux_camera_choices = Mock()
        s._refresh_photo_controls = Mock()
        s.show_voice_notice = Mock()
        s.set_controls_enabled = Mock()
        s.save_conversation_history = Mock()
        s.stop_realtime_voice = Mock()
        s.send_attached_photo = Mock()
        self.access = self.enterContext(patch("os.access", return_value=True))
        self.ffmpeg = self.enterContext(patch("shutil.which", return_value="/usr/bin/ffmpeg"))

    def click(self):
        self.s.open_photo_picker("camera")

    def result(self, photo=None, error=None):
        _, _, done = self.s._run_linux_camera_capture.call_args.args
        done(photo, error)

    def photo(self):
        return Mock(preview_only=False)

    def test_one_click_attaches_without_popup_or_upload(self):
        self.click()
        device, event, done = self.s._run_linux_camera_capture.call_args.args
        self.assertEqual(device, "/dev/video0")
        self.assertTrue(self.s._photo_selecting)
        self.assertEqual(self.s.camera_btn.text, "Taking photo...")
        photo = self.photo()
        self.result(photo)
        self.assertIs(self.s._pending_photo, photo)
        self.assertFalse(self.s._photo_selecting)
        self.assertEqual(self.s.camera_btn.text, "Camera")
        self.assertEqual(self.s._linux_camera_device, device)
        self.s._open_linux_camera_choices.assert_not_called()
        self.s.send_attached_photo.assert_not_called()

    def test_retake_replaces_previous_photo_only_after_success(self):
        self.s._linux_camera_device = "/dev/video1"
        old = self.s._pending_photo = self.photo()
        self.click()
        self.assertEqual(self.s._run_linux_camera_capture.call_args.args[0], "/dev/video1")
        old.remove.assert_not_called()
        fresh = self.photo()
        self.result(fresh)
        old.remove.assert_called_once()
        self.assertIs(self.s._pending_photo, fresh)

    def test_missing_preferred_camera_uses_available_device(self):
        self.s._linux_camera_device = "/dev/video8"
        self.click()
        self.assertEqual(self.s._run_linux_camera_capture.call_args.args[0], "/dev/video0")

    def test_another_camera_offered_only_after_failure(self):
        old = self.s._pending_photo = self.photo()
        self.click()
        self.s._open_linux_camera_choices.assert_not_called()
        self.result(error="Default webcam is busy")
        self.s._open_linux_camera_choices.assert_called_once_with(
            ["/dev/video0", "/dev/video1"], "/dev/video0", "Default webcam is busy")
        self.assertIs(self.s._pending_photo, old)
        old.remove.assert_not_called()
        self.assertTrue(self.s._photo_selecting)
        self.assertEqual(self.s.camera_btn.text, "Camera")

    def _enable_fallback_widgets(self):
        widgets = []

        class FakeWidget:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)
                self.handlers = {}
                self.children = []
                widgets.append(self)

            def add_widget(self, widget):
                self.children.append(widget)

            def bind(self, **handlers):
                self.handlers.update(handlers)

            def open(self):
                self.opened = True

            def dismiss(self):
                self.opened = False
                if "on_dismiss" in self.handlers:
                    self.handlers["on_dismiss"](self)

        module = types.ModuleType("kivy.uix.spinner")
        module.Spinner = FakeWidget
        self.enterContext(patch.dict(sys.modules, {"kivy.uix.spinner": module}))
        self.ns.update(BoxLayout=FakeWidget, Label=FakeWidget, Button=FakeWidget,
                       Popup=FakeWidget, height=lambda n: n)
        s = self.s
        s._open_linux_camera_choices = type(s)._open_linux_camera_choices.__get__(s)
        return widgets

    def test_failure_dialog_capture_selects_alternative_and_remembers_it(self):
        widgets = self._enable_fallback_widgets()
        self.click()
        self.result(error="Default camera failed")
        capture = next(w for w in widgets if getattr(w, "text", None) == "Take photo")
        popup = next(w for w in widgets if getattr(w, "title", None) == "Webcam")
        self.assertTrue(popup.opened)
        capture.handlers["on_release"](capture)
        self.assertEqual(self.s._run_linux_camera_capture.call_args.args[0], "/dev/video1")
        photo = self.photo()
        self.result(photo)
        self.assertFalse(popup.opened)
        self.assertIs(self.s._pending_photo, photo)
        self.assertEqual(self.s._linux_camera_device, "/dev/video1")
        self.assertFalse(self.s._photo_selecting)

    def test_failure_dialog_cancel_reenables_controls_without_capturing(self):
        widgets = self._enable_fallback_widgets()
        self.click()
        self.result(error="Default webcam failed")
        cancel = next(w for w in widgets if getattr(w, "text", None) == "Cancel")
        cancel.handlers["on_release"](cancel)
        self.s._run_linux_camera_capture.assert_called_once()
        self.assertFalse(self.s._photo_selecting)
        self.assertIsNone(self.s._linux_camera_cancel)

    def test_single_camera_error_releases_controls(self):
        self.devices.return_value = [Path("/dev/video0")]
        old = self.s._pending_photo = self.photo()
        self.click()
        self.result(error="Camera is busy")
        self.s._open_linux_camera_choices.assert_not_called()
        self.s.show_voice_notice.assert_called_once_with("Camera is busy")
        self.assertIs(self.s._pending_photo, old)
        self.assertFalse(self.s._photo_selecting)

    def test_leaving_cancels_capture_and_discards_late_photo(self):
        self.click()
        event = self.s._run_linux_camera_capture.call_args.args[1]
        self.s.on_leave()
        self.assertTrue(event.is_set())
        photo = self.photo()
        self.result(photo)
        photo.remove.assert_called_once()
        self.assertIsNone(self.s._pending_photo)
        self.s._open_linux_camera_choices.assert_not_called()
        self.assertFalse(self.s._photo_selecting)

    def test_close_cancels_and_never_attaches_late_photo(self):
        self.click()
        event = self.s._run_linux_camera_capture.call_args.args[1]
        self.s.dispose_pending_photo()
        self.assertTrue(event.is_set())
        photo = self.photo()
        self.result(photo)
        photo.remove.assert_called_once()
        self.assertIsNone(self.s._pending_photo)

    def test_second_click_during_capture_is_ignored(self):
        self.click()
        self.click()
        self.s._run_linux_camera_capture.assert_called_once()

    def test_no_devices_reports_error_without_opening_popup(self):
        self.devices.return_value = []
        self.click()
        self.s._run_linux_camera_capture.assert_not_called()
        self.s._open_linux_camera_choices.assert_not_called()
        self.s.show_voice_notice.assert_called_once()
        self.assertFalse(self.s._photo_selecting)

    def test_no_ffmpeg_does_not_open_camera(self):
        self.ffmpeg.return_value = None
        self.click()
        self.s._run_linux_camera_capture.assert_not_called()
        self.s._open_linux_camera_choices.assert_not_called()
        self.assertIn("FFmpeg", self.s.voice_status.text)


if __name__ == "__main__":
    unittest.main()
