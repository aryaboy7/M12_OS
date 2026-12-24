"""Desktop live-camera checks. Hardware-free synthetic FFmpeg and UI fakes."""
import ast
import importlib.util
import io
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("m12_camera_photos", ROOT / "services/photo_attachment.py")
photos = importlib.util.module_from_spec(spec)
spec.loader.exec_module(photos)


class PreviewBackendTests(unittest.TestCase):
    def test_jpeg_parser_handles_split_markers_and_multiple_frames(self):
        from PIL import Image
        stream = io.BytesIO()
        Image.new("RGB", (20, 20), "red").save(stream, format="JPEG")
        frame = stream.getvalue()
        parser = photos._JpegFrameBuffer()
        found = []
        data = b"garbage" + frame + frame
        for i in range(0, len(data), 7):
            found.extend(parser.feed(data[i:i+7]))
        self.assertEqual(found, [frame, frame])
        self.assertEqual(parser.buffer, bytearray())

    def test_snapshot_uses_selected_frame_and_removes_raw_copy(self):
        from PIL import Image
        stream = io.BytesIO()
        Image.new("RGB", (100, 60), "red").save(stream, format="JPEG")
        with tempfile.TemporaryDirectory() as td:
            attachment = photos.prepare_linux_camera_frame(stream.getvalue(), td)
            self.assertEqual(list(Path(td).iterdir()), [attachment.path])
            with Image.open(attachment.path) as image:
                self.assertEqual(image.size, (100, 60))
                r, g, b = image.getpixel((50, 30))
                self.assertGreater(r, 240)
                self.assertLess(g+b, 20)
            attachment.remove()
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_cancelled_before_start_never_opens_camera(self):
        cancelled = threading.Event()
        cancelled.set()
        preview = photos.LinuxCameraPreview("/dev/video0", cancelled)
        with patch.object(photos.subprocess, "Popen") as popen:
            preview.run()
            popen.assert_not_called()
        self.assertTrue(preview.finished.is_set())
        self.assertIsNone(preview.error)

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("ffmpeg"),
                         "Linux FFmpeg is required for synthetic preview")
    def test_real_ffmpeg_pipe_updates_frames_and_releases_process(self):
        device = Path("/dev/video0")
        preview = photos.LinuxCameraPreview(device, threading.Event(), timeout=5)
        ffmpeg = shutil.which("ffmpeg")
        command = preview._command(ffmpeg)
        # Substitute only the source with a synthetic moving pattern.
        command[command.index("-f"):command.index("-i")+2] = [
            "-re", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10"]
        preview._command = lambda _: command
        from PIL import Image
        real_popen = photos.subprocess.Popen
        processes = []
        def launch(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process
        with patch.object(photos, "linux_camera_devices", return_value=[device]), \
             patch.object(photos.os, "access", return_value=True), \
             patch.object(photos.subprocess, "Popen", side_effect=launch):
            thread = threading.Thread(target=preview.run)
            thread.start()
            try:
                deadline = time.monotonic() + 8
                while preview.latest_frame()[0] < 3 and not preview.finished.is_set() and time.monotonic() < deadline:
                    time.sleep(0.05)
                sequence, frame = preview.latest_frame()
                self.assertGreaterEqual(sequence, 3, preview.error)
                self.assertTrue(frame.startswith(b"\xff\xd8"))
                with Image.open(io.BytesIO(frame)) as image:
                    image.verify()
            finally:
                preview.stop()
                thread.join(8)
            self.assertFalse(thread.is_alive())
            self.assertTrue(preview.finished.is_set())
            self.assertIsNone(preview.latest_frame()[1])
            self.assertTrue(processes and all(p.poll() is not None for p in processes))


class DesktopUiTests(unittest.TestCase):
    def setup_ui(self, platform="linux"):
        path = ROOT / "screens/ai_screen.py"
        tree = ast.parse(path.read_text())
        node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "AIScreen")
        widgets, streams, events = [], [], []
        self.widgets, self.streams, self.events = widgets, streams, events

        class Widget:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)
                self.handlers = {}
                self.children = []
                self.texture = None
                widgets.append(self)
            def add_widget(self, child, index=None):
                if index is None:
                    self.children.append(child)
                else:
                    self.children.insert(index, child)
            def bind(self, **handlers):
                self.handlers.update(handlers)
            def open(self):
                self.opened = True
            def dismiss(self):
                self.opened = False
                self.handlers["on_dismiss"](self)
        class Preview:
            def __init__(self, device, cancelled):
                self.device = device
                self.cancelled = cancelled
                self.finished = threading.Event()
                self.error = None
                self.seq, self.frame = 0, None
                streams.append(self)
            def run(self):
                pass
            def stop(self):
                self.finished.set()
            def latest_frame(self):
                return self.seq, self.frame
        class Task:
            def __init__(self, target, **kwargs):
                self.target = target
            def start(self):
                self.target()
        def schedule_interval(callback, delay):
            event = SimpleNamespace(callback=callback, cancel=Mock())
            events.append(event)
            return event
        clock = SimpleNamespace(schedule_interval=schedule_interval,
                                schedule_once=lambda fn, delay: fn(0))
        core = types.ModuleType("kivy.core.image")
        core.Image = lambda fp, **kw: SimpleNamespace(texture=fp.read())
        spinner = types.ModuleType("kivy.uix.spinner")
        spinner.Spinner = Widget
        native_camera = types.ModuleType("kivy.uix.camera")
        native_camera.Camera = Widget
        mac_preview = types.ModuleType("utils.macos_camera_orientation")
        self.mac_preview = Widget()
        self.mac_preview.refresh = Mock(return_value=True)
        self.mac_preview.rotate = Mock()
        self.mac_preview.save = Mock()
        self.mac_preview.release = Mock()
        mac_preview.create_macos_camera_preview = Mock(return_value=self.mac_preview)
        self.enterContext(patch.dict(sys.modules, {"kivy.core.image": core,
                         "kivy.uix.spinner": spinner, "kivy.uix.camera": native_camera,
                         "utils.macos_camera_orientation": mac_preview}))
        self.enterContext(patch("os.access", return_value=True))
        self.enterContext(patch("shutil.which", return_value="/usr/bin/ffmpeg"))
        self.prepare = Mock(return_value=Mock(preview_only=False))
        ns = dict(Screen=object, platform=platform, Image=Widget, BoxLayout=Widget,
                  Label=Widget, Button=Widget, Popup=Widget, height=lambda n:n,
                  font=lambda n:n, Clock=clock, threading=SimpleNamespace(
                      Event=threading.Event, Thread=Task), Path=Path,
                  linux_camera_devices=lambda:[Path("/dev/video0"), Path("/dev/video1")],
                  LinuxCameraPreview=Preview, prepare_linux_camera_frame=self.prepare)
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), ns)
        cls = ns["AIScreen"]
        s = self.s = cls.__new__(cls)
        s._linux_camera_device = None
        s._linux_camera_cancel = None
        s._photo_disposed = False
        s.control_mode = False
        s.voice_status = SimpleNamespace(text="")
        s._finish_photo_selection = Mock()
        s._finish_linux_camera_cancel = Mock()
        s._open_linux_still_camera = Mock()
        s._prepare_desktop_photo = Mock()
        return s

    def widget(self, **attrs):
        return next(w for w in self.widgets if
                    all(getattr(w, key, None) == val for key, val in attrs.items()))

    def test_linux_default_live_preview_then_exact_displayed_frame(self):
        s = self.setup_ui()
        s._open_desktop_camera()
        stream = self.streams[-1]
        self.assertEqual(stream.device, "/dev/video0")
        capture = self.widget(text="Take photo")
        self.assertTrue(capture.disabled)
        stream.seq, stream.frame = 1, b"displayed-frame"
        self.events[-1].callback(0.1)
        self.assertFalse(capture.disabled)
        # A newer frame arrives before the UI renders it: save displayed frame.
        stream.seq, stream.frame = 2, b"newer-not-displayed"
        capture.handlers["on_release"](capture)
        self.prepare.assert_called_once_with(b"displayed-frame")
        self.assertTrue(stream.finished.is_set())
        s._finish_photo_selection.assert_called_once_with(self.prepare.return_value, None)

    def test_linux_cancel_stops_preview_without_saving(self):
        s = self.setup_ui()
        s._open_desktop_camera()
        cancel = self.widget(text="Cancel")
        cancel.handlers["on_release"](cancel)
        self.assertTrue(self.streams[0].finished.is_set())
        self.prepare.assert_not_called()
        s._finish_linux_camera_cancel.assert_called_once()

    def test_linux_failure_shows_alternative_and_retry(self):
        self.setup_ui()._open_desktop_camera()
        first = self.streams[0]
        first.error = "Webcam failed"
        first.finished.set()
        self.events[-1].callback(0.1)
        retry = self.widget(text="Retry")
        chooser = self.widget(values=["/dev/video0", "/dev/video1"])
        self.assertFalse(chooser.disabled)
        self.assertEqual(chooser.text, "/dev/video1")
        retry.handlers["on_release"](retry)
        self.assertEqual(self.streams[-1].device, "/dev/video1")

    def test_linux_failure_preserves_working_still_camera_fallback(self):
        s = self.setup_ui()
        s._open_desktop_camera()
        self.streams[0].finished.set()
        self.events[-1].callback(0.1)
        still = self.widget(text="Still photo")
        self.assertFalse(still.disabled)
        still.handlers["on_release"](still)
        s._open_linux_still_camera.assert_called_once()
        self.prepare.assert_not_called()

    def test_native_desktop_camera_has_same_preview_and_take_photo(self):
        for plat in ("win", "macosx"):
            with self.subTest(platform=plat):
                s = self.setup_ui(plat)
                s._open_desktop_camera()
                device = self.widget(index=0)
                self.assertTrue(device.play)
                self.assertEqual(self.streams, [])
                capture = self.widget(text="Take photo")
                self.assertTrue(capture.disabled)
                device.texture = Mock()
                self.events[-1].callback(0.1)
                self.assertFalse(capture.disabled)
                if plat == "macosx":
                    self.mac_preview.refresh.assert_called_once_with(device.texture)
                    rotate = self.widget(text="Rotate")
                    self.assertFalse(rotate.disabled)
                    rotate.handlers["on_release"](rotate)
                    self.mac_preview.rotate.assert_called_once_with(rotate)
                else:
                    self.assertFalse(any(getattr(w, "text", None) == "Rotate" for w in self.widgets))
                capture.handlers["on_release"](capture)
                self.assertFalse(device.play)
                s._prepare_desktop_photo.assert_called_once()
                path = Path(s._prepare_desktop_photo.call_args.args[0])
                if plat == "macosx":
                    self.mac_preview.save.assert_called_once_with(str(path))
                    self.mac_preview.release.assert_called_once()
                    device.texture.save.assert_not_called()
                else:
                    device.texture.save.assert_called_once_with(str(path), flipped=False)
                path.unlink(missing_ok=True)

if __name__ == "__main__":
    unittest.main()
