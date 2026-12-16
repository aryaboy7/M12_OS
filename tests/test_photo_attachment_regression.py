"""M12-002/003 headless tests: image normalization, privacy, requests and hook."""
import ast
import asyncio
import base64
import concurrent.futures
import importlib.util
import queue
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from types import SimpleNamespace
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


photos = load_module("services/photo_attachment.py", "m12_test_photos")
hook = load_module("tools/p4a_hooks.py", "m12_test_hook")


def load_class(path, name, **kwargs):
    tree = ast.parse((ROOT / path).read_text())
    node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name)
    namespace = dict(asyncio=asyncio, base64=base64, concurrent=concurrent,
                     time=time, threading=threading, queue=queue, **kwargs)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(ROOT / path), "exec"),
         namespace)
    return namespace[name]


def _jpeg_url():
    return "data:image/jpeg;base64," + base64.b64encode(
        b"\xff\xd8\xff\xdb123456789").decode()


class PhotoPreparationTests(unittest.TestCase):
    def setUp(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Desktop Pillow not installed")
        self.Image = Image
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def test_normalizes_without_modifying_original(self):
        source = self.directory / "original.png"
        self.Image.new("RGBA", (2048, 1024), (255, 0, 0, 100)).save(source)
        before = source.read_bytes()
        attachment = photos.prepare_desktop_image(source, self.directory / "copies")
        self.assertNotEqual(attachment.path, source)
        self.assertEqual(source.read_bytes(), before)
        with self.Image.open(attachment.path) as result:
            self.assertEqual(result.format, "JPEG")
            self.assertEqual(result.size, (1600, 800))
            self.assertFalse(result.getexif())
        self.assertTrue(attachment.data_url().startswith("data:image/jpeg;base64,"))
        attachment.remove()
        self.assertTrue(source.exists())
        self.assertFalse(attachment.path.exists())

    def test_applies_exif_rotation_but_does_not_copy_metadata(self):
        source = self.directory / "rotated.jpg"
        image = self.Image.new("RGB", (120, 80), "red")
        exif = image.getexif()
        exif[274] = 6
        exif[270] = "private description"
        image.save(source, exif=exif)
        attachment = photos.prepare_desktop_image(source, self.directory)
        with self.Image.open(attachment.path) as result:
            self.assertEqual(result.size, (80, 120))
            self.assertNotIn(270, result.getexif())
            self.assertNotIn(274, result.getexif())
        attachment.remove()

    def test_invalid_photo_does_not_leave_temp_copy(self):
        source = self.directory / "invalid.jpg"
        source.write_text("not a picture")
        target = self.directory / "copies"
        with self.assertRaises(Exception):
            photos.prepare_desktop_image(source, target)
        self.assertEqual(list(target.iterdir()), [])
        self.assertTrue(source.exists())


class RealtimePhotoTests(unittest.TestCase):
    def setUp(self):
        self.rt = load_class("services/realtime_voice_service.py", "RealtimeVoiceService")
        self.service = self.rt.__new__(self.rt)
        s = self.service
        s._stop_event = threading.Event()
        s._retired = threading.Event()
        s._conversation_active = threading.Event()
        s._text_input_mode = True
        s._emit_status = Mock()
        s._create_response_once = AsyncMock(return_value=True)
        self.connection = SimpleNamespace(conversation=SimpleNamespace(
            item=SimpleNamespace(create=AsyncMock())))

    def test_typed_question_and_image_are_one_user_message(self):
        s = self.service
        url = _jpeg_url()
        asyncio.run(s._send_text_request(self.connection, "What is this?", url))
        item = self.connection.conversation.item.create.call_args.kwargs["item"]
        self.assertEqual(item["role"], "user")
        self.assertEqual(item["content"][0], {"type":"input_text", "text":"What is this?"})
        self.assertEqual(item["content"][1]["type"], "input_image")
        self.assertEqual(item["content"][1]["image_url"], url)
        s._create_response_once.assert_awaited_once()

    def test_text_only_path_still_works(self):
        asyncio.run(self.service._send_text_request(self.connection, "Hello"))
        item = self.connection.conversation.item.create.call_args.kwargs["item"]
        self.assertEqual(item["content"], [{"type":"input_text","text":"Hello"}])

    def test_voice_context_has_no_automatic_response(self):
        asyncio.run(self.service._send_text_request(
            self.connection, "Wait for a question", _jpeg_url(), respond=False))
        self.service._create_response_once.assert_not_awaited()
        self.connection.conversation.item.create.assert_awaited_once()

    def test_invalid_image_never_leaves_application(self):
        with self.assertRaises(ValueError):
            asyncio.run(self.service._send_text_request(self.connection, "Question", "file:///private"))
        self.connection.conversation.item.create.assert_not_awaited()

    def test_voice_enables_microphone_only_after_photo_submission(self):
        s = self.service
        actions = []
        s.send_text = Mock(side_effect=lambda *args, **kwargs:
                           actions.append(("image", kwargs["respond"])) or True)
        s.start_conversation = Mock(side_effect=lambda **kwargs: actions.append(("voice", True)) or True)
        self.assertTrue(s.start_conversation_with_photo(_jpeg_url()))
        self.assertEqual(actions, [("image", False), ("voice", True)])

    def test_stop_between_image_and_voice_prevents_microphone_activation(self):
        s = self.service
        def send(*args, **kwargs):
            s._retired.set()
            return True
        s.send_text = Mock(side_effect=send)
        s.start_conversation = Mock()
        self.assertFalse(s.start_conversation_with_photo(_jpeg_url()))
        s.start_conversation.assert_not_called()

    def test_stopped_service_never_sends_image(self):
        self.service._stop_event.set()
        asyncio.run(self.service._send_text_request(self.connection, "Question", _jpeg_url()))
        self.connection.conversation.item.create.assert_not_awaited()

    def test_image_error_does_not_expose_data_url(self):
        text = self.service._redact_image_error("invalid " + _jpeg_url())
        self.assertNotIn("base64", text)

    def test_sender_completes_before_voice_can_start(self):
        s = self.service
        async def run():
            s._send_queue = asyncio.Queue()
            completion = concurrent.futures.Future()
            await s._send_queue.put({"type":"text","text":"Question",
                                     "image_url":_jpeg_url(), "respond":False,
                                     "completion":completion})
            await s._send_queue.put(None)
            await s._send_events(self.connection)
            self.assertTrue(completion.result())
        asyncio.run(run())
        self.connection.conversation.item.create.assert_awaited_once()
        s._create_response_once.assert_not_awaited()

    def test_cancelled_queued_image_does_not_send(self):
        s = self.service
        async def run():
            s._send_queue = asyncio.Queue()
            future = concurrent.futures.Future()
            future.cancel()
            await s._send_queue.put({"type": "text", "text":"ignore", "image_url":_jpeg_url(),
                                     "completion":future})
            await s._send_queue.put(None)
            await s._send_events(self.connection)
        asyncio.run(run())
        self.connection.conversation.item.create.assert_not_awaited()


class ScreenPrivacyTests(unittest.TestCase):
    def setUp(self):
        self.cls = load_class("screens/ai_screen.py", "AIScreen", Screen=object)
        self.screen = self.cls.__new__(self.cls)
        s = self.screen
        s._pending_photo = None
        s._photo_selecting = False
        s._photo_sending = False
        s._photo_disposed = False
        s._photo_picker = None
        s.set_controls_enabled = Mock()
        s._refresh_photo_controls = Mock()
        s._get_realtime_service = Mock()
        s.voice_status = SimpleNamespace(text="")
        s.show_voice_notice = Mock()

    def test_select_only_changes_local_preview(self):
        photo = Mock(preview_only=False)
        self.screen._finish_photo_selection(photo, None)
        self.assertIs(self.screen._pending_photo, photo)
        self.screen._get_realtime_service.assert_not_called()

    def test_cancel_preserves_old_photo(self):
        old = Mock()
        self.screen._pending_photo = old
        self.screen._finish_photo_selection(None, None)
        self.assertIs(self.screen._pending_photo, old)
        old.remove.assert_not_called()

    def test_remove_does_not_create_network_session(self):
        photo = Mock()
        self.screen._pending_photo = photo
        self.screen.remove_pending_photo()
        photo.remove.assert_called_once()
        self.assertIsNone(self.screen._pending_photo)
        self.screen._get_realtime_service.assert_not_called()

    def test_disposed_screen_discards_old_picker_result(self):
        self.screen._photo_disposed = True
        photo = Mock()
        self.screen._finish_photo_selection(photo, None)
        photo.remove.assert_called_once()
        self.assertIsNone(self.screen._pending_photo)


class AndroidPickerTests(unittest.TestCase):
    def test_cancelled_picker_returns_no_photo(self):
        callback = Mock()
        picker = photos.AndroidPhotoPicker(callback)
        picker._kind = "gallery"
        picker._unbind = Mock()
        picker._on_activity_result(picker.GALLERY_REQUEST, 0, None)
        callback.assert_called_once_with(None, None)
        self.assertIsNone(picker._kind)

    def test_gallery_result_passes_content_uri_only_to_decoder(self):
        done = threading.Event()
        photo, uri = Mock(), Mock()
        callback = Mock(side_effect=lambda *args: done.set())
        picker = photos.AndroidPhotoPicker(callback)
        picker._kind = "gallery"
        picker._activity = Mock()
        picker._unbind = Mock()
        with patch.object(photos, "prepare_android_uri", return_value=photo) as decode:
            picker._on_activity_result(picker.GALLERY_REQUEST, -1,
                                       SimpleNamespace(getData=lambda: uri))
            self.assertTrue(done.wait(1))
        decode.assert_called_once_with(picker._activity, uri)
        callback.assert_called_once_with(photo, None)

    def test_unrelated_activity_result_is_ignored(self):
        callback = Mock()
        picker = photos.AndroidPhotoPicker(callback)
        picker._kind = "camera"
        picker._on_activity_result(10, -1, Mock())
        callback.assert_not_called()

    def test_camera_cancel_removes_only_owned_temporary_file(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "capture.jpg"
            path.write_bytes(b"temp")
            original = Path(root) / "unrelated.jpg"
            original.write_bytes(b"keep")
            picker = photos.AndroidPhotoPicker(Mock())
            picker._kind = "camera"
            picker._camera_path = path
            picker._unbind = Mock()
            picker._on_activity_result(picker.CAMERA_REQUEST, 0, None)
            self.assertFalse(path.exists())
            self.assertEqual(original.read_bytes(), b"keep")

class AndroidManifestTests(unittest.TestCase):
    def test_hook_adds_private_provider_and_only_camera_cache_path(self):
        with tempfile.TemporaryDirectory() as temp:
            main = Path(temp) / "m12os/src/main"
            main.mkdir(parents=True)
            manifest = main / "AndroidManifest.xml"
            manifest.write_text('<manifest xmlns:android="http://schemas.android.com/apk/res/android"><application></application></manifest>')
            toolchain = SimpleNamespace(ctx=SimpleNamespace(dist_dir=temp))
            hook.before_apk_assemble(toolchain)
            hook.before_apk_assemble(toolchain)
            android = "{http://schemas.android.com/apk/res/android}"
            providers = ElementTree.parse(manifest).findall("./application/provider")
            # The APK installer has its own separately scoped provider.
            # The camera must still have exactly one private provider.
            photo_providers = [p for p in providers if p.attrib.get(android+"name")
                               == "com.m12os.m12os.M12PhotoFileProvider"]
            self.assertEqual(len(photo_providers), 1)
            provider = photo_providers[0]
            self.assertEqual(provider.attrib[android+"authorities"], "${applicationId}.m12photos")
            self.assertEqual(provider.attrib[android+"exported"], "false")
            self.assertEqual(provider.attrib[android+"grantUriPermissions"], "true")
            paths = ElementTree.parse(main/"res/xml/m12_photo_paths.xml").getroot()
            self.assertEqual(len(paths), 1)
            self.assertEqual(paths[0].tag, "cache-path")
            self.assertEqual(paths[0].attrib["path"], "m12_camera/")


if __name__ == "__main__":
    unittest.main()
