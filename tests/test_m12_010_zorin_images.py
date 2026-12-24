"""Headless M12-010 checks. No live camera, network, key or Kivy window."""
import ast
import asyncio
import base64
import importlib.util
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("m12_zorin_photo", ROOT / "services/photo_attachment.py")
photos = importlib.util.module_from_spec(spec)
spec.loader.exec_module(photos)


class CameraTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.device = Path("/dev/video0")
        self.cancelled = threading.Event()
        for name, value in (("linux_camera_devices", [self.device]), ("os.access", True),
                            ("shutil.which", "/usr/bin/ffmpeg")):
            patcher = patch.object(photos, name, return_value=value) if "." not in name else patch.object(
                getattr(photos, name.split(".")[0]), name.split(".")[1], return_value=value)
            mock = patcher.start()
            self.addCleanup(patcher.stop)
            setattr(self, name.replace(".", "_"), mock)
        self.popen = patch.object(photos.subprocess, "Popen").start()
        self.addCleanup(patch.stopall)

    def capture(self, **kwargs):
        return photos.capture_linux_camera_photo(self.device, self.cancelled,
                                                 directory=self.directory, **kwargs)

    def test_missing_device(self):
        self.linux_camera_devices.return_value = []
        with self.assertRaisesRegex(ValueError, "no longer connected"):
            self.capture()
        self.popen.assert_not_called()

    def test_permission_denied(self):
        self.os_access.return_value = False
        with self.assertRaises(PermissionError):
            self.capture()
        self.popen.assert_not_called()

    def test_missing_ffmpeg(self):
        self.shutil_which.return_value = None
        with self.assertRaisesRegex(RuntimeError, "FFmpeg"):
            self.capture()
        self.popen.assert_not_called()

    def test_cancel_before_capture(self):
        self.cancelled.set()
        self.assertIsNone(self.capture())
        self.popen.assert_not_called()
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_failure_removes_raw_file(self):
        self.popen.return_value = Mock(poll=Mock(return_value=1), returncode=1)
        with self.assertRaisesRegex(RuntimeError, "could not capture"):
            self.capture()
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_cancel_during_capture_stops_process(self):
        process = Mock(poll=Mock(return_value=None))
        def launch(*args, **kwargs):
            self.cancelled.set()
            return process
        self.popen.side_effect = launch
        self.assertIsNone(self.capture())
        process.terminate.assert_called_once()
        process.wait.assert_called_once()
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_timeout_stops_process(self):
        process = Mock(poll=Mock(return_value=None))
        self.popen.return_value = process
        with self.assertRaises(TimeoutError):
            self.capture(timeout=0)
        process.terminate.assert_called_once()
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_single_frame_normalized_and_no_audio(self):
        from PIL import Image
        def launch(args, **kwargs):
            self.assertEqual(args[args.index("-frames:v") + 1], "1")
            self.assertIn("-an", args)
            self.assertNotIn("shell", kwargs)
            Image.new("RGB", (2000, 1000), "blue").save(args[-1], format="JPEG")
            return Mock(poll=Mock(return_value=0), returncode=0)
        self.popen.side_effect = launch
        photo = self.capture()
        self.assertEqual(list(self.directory.iterdir()), [photo.path])
        self.assertTrue(photo.data_url().startswith(photos.JPEG_PREFIX))
        with Image.open(photo.path) as image:
            self.assertEqual(image.size, (1600, 800))
        photo.remove()
        self.assertEqual(list(self.directory.iterdir()), [])


def screen(platform_name):
    tree = ast.parse((ROOT / "screens/ai_screen.py").read_text())
    node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "AIScreen")
    ns = dict(Screen=object, platform=platform_name)
    exec(compile(ast.Module(body=[node], type_ignores=[]), "screen", "exec"), ns)
    cls = ns["AIScreen"]
    obj = cls.__new__(cls)
    for flag in ("realtime_voice_active", "realtime_voice_connecting",
                 "realtime_typed_request_active", "continuous_voice",
                 "voice_is_busy", "speech_is_busy", "control_mode"):
        setattr(obj, flag, False)
    obj.stop_realtime_voice = Mock()
    obj.start_realtime_voice = Mock()
    obj.send_attached_photo = Mock()
    obj.start_control_voice_input = Mock()
    obj._open_linux_live_camera = Mock()
    obj.voice_status = SimpleNamespace(text="")
    obj.show_voice_notice = Mock()
    obj._pending_photo = object()
    return obj


class ScreenTests(unittest.TestCase):
    def test_linux_camera_route(self):
        obj = screen("linux")
        obj._open_desktop_camera()
        obj._open_linux_live_camera.assert_called_once()

    def test_linux_regular_voice_includes_pending_photo(self):
        obj = screen("linux")
        obj.start_voice_input()
        obj.send_attached_photo.assert_called_once_with(by_voice=True)
        obj.start_realtime_voice.assert_not_called()

    def test_no_photo_keeps_regular_voice(self):
        obj = screen("linux")
        obj._pending_photo = None
        obj.start_voice_input()
        obj.start_realtime_voice.assert_called_once()

    def test_stop_has_priority(self):
        obj = screen("linux")
        obj.realtime_voice_active = True
        obj.start_voice_input()
        obj.stop_realtime_voice.assert_called_once()
        obj.send_attached_photo.assert_not_called()

    def test_android_keeps_existing_regular_voice(self):
        obj = screen("android")
        obj.start_voice_input()
        obj.start_realtime_voice.assert_called_once()
        obj.send_attached_photo.assert_not_called()

    def test_auth_failure_stops_and_keeps_attachment(self):
        obj = screen("linux")
        before = obj._pending_photo
        obj._finish_realtime_error("invalid_request_error.invalid_api_key")
        obj.stop_realtime_voice.assert_called_once()
        self.assertIn("API key rejected", obj.voice_status.text)
        self.assertIs(obj._pending_photo, before)


class PhotoRoutingTests(unittest.TestCase):
    def setUp(self):
        path = ROOT / "services/realtime_voice_service.py"
        tree = ast.parse(path.read_text())
        node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "RealtimeVoiceService")
        ns = dict(base64=base64)
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), ns)
        cls = ns["RealtimeVoiceService"]
        s = self.service = cls.__new__(cls)
        s._stop_event = threading.Event()
        s._retired = threading.Event()
        s._response_in_progress = False
        s._focus_photo_questions = True
        s._photo_response_pending = False
        s._emit_status = Mock()
        self.connection = SimpleNamespace(
            conversation=SimpleNamespace(item=SimpleNamespace(create=AsyncMock())),
            response=SimpleNamespace(create=AsyncMock()))
        self.url = photos.JPEG_PREFIX + base64.b64encode(b"\xff\xd8\xfffakejpegs").decode()

    def test_typed_photo_uses_attached_bytes_and_disables_tools_for_one_response(self):
        s = self.service
        asyncio.run(s._send_text_request(self.connection, "Describe this photo", self.url))
        item = self.connection.conversation.item.create.call_args.kwargs["item"]
        self.assertIn("Analyze the actual picture", item["content"][0]["text"])
        self.assertIn("Describe this photo", item["content"][0]["text"])
        self.assertEqual(item["content"][1]["image_url"], self.url)
        self.connection.response.create.assert_awaited_once_with(response={"tool_choice": "none"})
        self.assertFalse(s._photo_response_pending)
        s._response_in_progress = False
        self.connection.response.create.reset_mock()
        asyncio.run(s._send_text_request(self.connection, "What time is it?"))
        self.connection.response.create.assert_awaited_once_with()

    def test_spoken_photo_waits_then_disables_tools_for_first_question(self):
        s = self.service
        asyncio.run(s._send_text_request(self.connection, "Wait for spoken question", self.url, respond=False))
        self.connection.response.create.assert_not_awaited()
        self.assertTrue(s._photo_response_pending)
        asyncio.run(s._create_response_once(self.connection))
        self.connection.response.create.assert_awaited_once_with(response={"tool_choice": "none"})
        self.assertFalse(s._photo_response_pending)

    def test_other_platforms_original_photo_protocol(self):
        s = self.service
        s._focus_photo_questions = False
        asyncio.run(s._send_text_request(self.connection, "Describe this photo", self.url))
        item = self.connection.conversation.item.create.call_args.kwargs["item"]
        self.assertEqual(item["content"][0]["text"], "Describe this photo")
        self.connection.response.create.assert_awaited_once_with()

    def test_stopped_session_does_not_send(self):
        s = self.service
        s._retired.set()
        asyncio.run(s._send_text_request(self.connection, "Describe this photo", self.url))
        self.connection.conversation.item.create.assert_not_awaited()
        self.connection.response.create.assert_not_awaited()


class LayoutTests(unittest.TestCase):
    def test_linux_input_height_covers_font_and_padding(self):
        # Exercise the actual small geometry block without a Kivy window.
        import math
        tree = ast.parse((ROOT / "screens/ai_screen.py").read_text())
        node = next(n for n in ast.walk(tree) if isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "input_padding_y" for t in n.targets))
        parent = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and node in n.body)
        i = parent.body.index(node)
        geometry = compile(ast.Module(body=parent.body[i:i+2], type_ignores=[]), "layout", "exec")
        for factor in (0.5, 1, 1.5, 2):
            for platform in ("linux", "android"):
                with self.subTest(factor=factor, platform=platform):
                    row = SimpleNamespace(size_hint_y=0.1, height=10)
                    font = 20 * factor
                    ns = dict(platform=platform, height=lambda n: max(1, round(n*factor)),
                              ai_ui={"input_font": font}, message_input_row=row, math=math)
                    exec(geometry, ns)
                    if platform == "linux":
                        self.assertIsNone(row.size_hint_y)
                        self.assertGreaterEqual(row.height, font*1.5+2*ns["input_padding_y"])
                    else:
                        self.assertEqual(row.size_hint_y, 0.1)


if __name__ == "__main__":
    unittest.main()
