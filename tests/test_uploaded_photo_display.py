"""M12-012 headless tests. No API credentials, Kivy window, or live network."""
import ast
import io
from pathlib import Path
import re
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
# Resolve the patched helper without importing unrelated app skills.
sys.path.insert(0, str(ROOT))
from services.conversation_photos import ConversationPhotos, is_local_photo_request, LOCAL_PHOTO_TOOL

# Sufficient bytes for the normalized-JPEG storage boundary. Test the actual
# image decoder separately on native devices; here we test exact byte ownership.
JPEG1 = b"\xff\xd8\xff\xdbdata-one\xff\xd9"
JPEG2 = b"\xff\xd8\xff\xdbdata-two\xff\xd9"


def load_class(relative, name, **namespace):
    tree = ast.parse((ROOT / relative).read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name)
    ns = {"re": re, "threading": threading, "Path": Path, "Screen": object, **namespace}
    exec(compile(ast.Module(body=[cls], type_ignores=[]), relative, "exec"), ns)
    return ns[name]


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "prepared.jpg"
        self.path.write_bytes(JPEG1)

    def test_exact_sent_bytes_survive_temp_removal(self):
        store = ConversationPhotos()
        store.remember(7, self.path)
        self.path.unlink()
        self.assertEqual(store.get(7), JPEG1)
        self.assertEqual(store.latest(), 7)
        self.assertFalse(self.path.exists())

    def test_each_block_gets_own_photo_and_latest(self):
        store = ConversationPhotos()
        store.remember(1, self.path)
        self.path.write_bytes(JPEG2)
        store.remember(5, self.path)
        self.assertEqual(store.get(1), JPEG1)
        self.assertEqual(store.get(5), JPEG2)
        self.assertEqual(store.latest(), 5)

    def test_limits_evict_oldest_not_current(self):
        store = ConversationPhotos(max_items=2)
        for i in range(3):
            store.remember(i, self.path)
        self.assertEqual(store.indices(), (1, 2))
        self.assertIsNone(store.get(0))
        limited = ConversationPhotos(max_bytes=len(JPEG1) + 1)
        limited.remember(0, self.path)
        limited.remember(1, self.path)
        self.assertEqual(limited.indices(), (1,))

    def test_clear_never_deletes_original_and_drops_all_bytes(self):
        store = ConversationPhotos()
        store.remember(1, self.path)
        store.clear()
        self.assertIsNone(store.latest())
        self.assertTrue(self.path.exists())
        self.assertEqual(store.indices(), ())

    def test_rejects_bad_data_without_mutating_store(self):
        store = ConversationPhotos()
        self.path.write_bytes(b"invalid")
        with self.assertRaises(ValueError):
            store.remember(1, self.path)
        self.assertEqual(store.indices(), ())


class IntentTests(unittest.TestCase):
    def test_local_phrases(self):
        for text in ("Show Uploaded Photo", "Show me the last uploaded picture",
                     "Show me this photo", "Display the picture that I uploaded",
                     "Can you show me my photo?", "Покажи загруженную фотографию",
                     "Покажи мне эту фотографию.", "Ты можешь показать мою фотографию?",
                     "Покажи последнее загруженное фото", LOCAL_PHOTO_TOOL):
            with self.subTest(text=text):
                self.assertTrue(is_local_photo_request(text))

    def test_public_search_and_analysis_not_intercepted(self):
        for text in ("Show me pictures of Bill Clinton", "Show a photo of Hillary Clinton",
                     "Show me more pictures", "Find images of a cat", "What is on this photo?",
                     "Show me a photo from London", "Покажи Хиллари Клинтон", "Покажи фото Клинтона",
                     "Что на фотографии?", "Найди фотографии кошек"):
            with self.subTest(text=text):
                self.assertFalse(is_local_photo_request(text))


class ScreenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "temporary.jpg"
        self.path.write_bytes(JPEG1)
        cls = load_class("screens/ai_screen.py", "AIScreen")
        self.screen = cls.__new__(cls)
        s = self.screen
        s.chat_text = "M12 AI:\nHello\n\nYou:\n[Photo attached] test"
        s._photo_chat_index = 1
        s._photo_disposed = False
        s._pending_photo = types.SimpleNamespace(path=self.path, remove=Mock(side_effect=self.path.unlink))
        s._photo_sending = True
        s._refresh_photo_controls = Mock()
        s.flush_chat_refresh = Mock()
        s._finish_realtime_started = Mock()
        s.log_system = Mock()
        s.voice_status = types.SimpleNamespace(text="")
        s.voice_language = "en"

    def test_confirmed_upload_retains_then_removes_temp(self):
        s = self.screen
        s._photo_send_finished(s._pending_photo, "test", False)
        self.assertFalse(self.path.exists())
        self.assertEqual(s._conversation_photos().get(1), JPEG1)
        self.assertIsNone(s._pending_photo)
        s.flush_chat_refresh.assert_called_once()
        self.assertNotIn(str(self.path), s.chat_text)

    def test_late_completion_after_dispose_does_not_retain(self):
        s = self.screen
        s._photo_disposed = True
        s._photo_send_finished(s._pending_photo, "test", False)
        self.assertIsNone(s._conversation_photos().latest())
        self.assertFalse(self.path.exists())

    def test_stale_photo_cannot_retain_replaced_pending_photo(self):
        s = self.screen
        other = types.SimpleNamespace(path=self.path, remove=Mock())
        s._photo_send_finished(other, "test", False)
        self.assertIsNone(s._conversation_photos().latest())
        self.assertTrue(self.path.exists())

    def test_failed_send_keeps_pending_and_does_not_create_thumbnail(self):
        s = self.screen
        s.stop_realtime_voice = Mock()
        s.show_voice_notice = Mock()
        s._photo_send_failed()
        self.assertIsNone(s._conversation_photos().latest())
        self.assertTrue(self.path.exists())
        self.assertIsNotNone(s._pending_photo)

    def test_named_button_and_local_request_show_latest_only(self):
        s = self.screen
        s._conversation_photos().remember(1, self.path)
        s._conversation_photos().remember(2, self.path)
        s._open_conversation_photo = Mock(return_value=True)
        s._show_uploaded_photo_button()
        s._open_conversation_photo.assert_called_once_with(2)
        self.assertIn("uploaded photograph", s.voice_status.text)
        self.assertIsNone(s._handle_local_photo_request("Show pictures of Bill Clinton"))

    def test_no_upload_returns_local_message_not_web_search(self):
        s = self.screen
        s._open_conversation_photo = Mock()
        self.assertIn("no uploaded photo", s._handle_local_photo_request("Show Uploaded Photo"))
        s._open_conversation_photo.assert_not_called()

    def test_clear_drops_images_and_dismisses_popup(self):
        s = self.screen
        s._conversation_photos().remember(1, self.path)
        popup = Mock()
        widget = types.SimpleNamespace(texture=object(), _m12_core=object())
        s._chat_photo_popups = [popup]
        s._chat_photo_widgets = {1: widget}
        s._clear_conversation_photos()
        popup.dismiss.assert_called_once()
        self.assertIsNone(widget.texture)
        self.assertIsNone(widget._m12_core)
        self.assertIsNone(s._conversation_photos().latest())
        self.assertTrue(self.path.exists())

    def test_inline_thumbnail_is_attached_to_correct_block_and_reused(self):
        from services import conversation_photos
        class LabelFake:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)
            def bind(self, **kwargs):
                pass
        cls = load_class("screens/ai_screen.py", "AIScreen", Label=LabelFake,
                         height=lambda value: value, platform="macosx",
                         ai_layout=lambda: {"chat_font": 18})
        s = cls.__new__(cls)
        s.chat_text = "M12 AI:\nHello\n\nYou:\n[Photo attached] question\n\nM12 AI:\nAnswer"
        s.chat_messages = Mock()
        s._update_chat_label_width = Mock()
        s._update_chat_label_height = Mock()
        s.open_chat_url = Mock()
        s.format_chat_links = lambda text: text
        s._conversation_photos().remember(1, self.path)
        thumb = types.SimpleNamespace(texture=object(), _m12_core=object())
        with patch.object(conversation_photos, "create_photo_thumbnail", return_value=thumb) as creator:
            s.render_chat_text()
            self.assertEqual(creator.call_args.args[0], JPEG1)
            children = [c.args[0] for c in s.chat_messages.add_widget.call_args_list]
            self.assertIs(children[2], thumb)
            self.assertTrue(children[1].text.startswith("You:"))
            # Stream append inside the same assistant block, no duplicate image decode.
            s.chat_text += " more text"
            s.render_chat_text()
            creator.assert_called_once()
            self.assertIs(s._chat_photo_widgets[1], thumb)

    def test_typed_path_precedes_ai(self):
        s = self.screen
        s._handle_local_photo_request = Mock(return_value="Displayed")
        s.set_controls_enabled = Mock()
        s.append_message = Mock()
        s.ai_router = Mock()
        s.realtime_voice_active = False
        s.continuous_voice = False
        s.voice_btn = types.SimpleNamespace(text="")
        s.process_message("Show Uploaded Photo")
        self.assertFalse(s.ai_is_busy)
        s.ai_router.process_local.assert_not_called()
        s.append_message.assert_any_call(speaker="M12 AI", message="Displayed")


class VoiceTests(unittest.TestCase):
    def setUp(self):
        cls = load_class("services/realtime_voice_service.py", "RealtimeVoiceService")
        self.service = cls.__new__(cls)
        self.service._route_local_request = Mock(return_value=(True, "Here is the uploaded photograph."))
        self.service._emit_local_answer = Mock()
        self.service._stop_event = threading.Event()
        self.service.language = "en"

    def test_local_voice_exits_before_model_response(self):
        s = self.service
        self.assertTrue(s._handle_uploaded_photo_transcript("Show Uploaded Photo"))
        s._route_local_request.assert_called_once_with("Show Uploaded Photo")
        s._emit_local_answer.assert_called_once()
        self.assertFalse(s._handle_uploaded_photo_transcript("Show me Bill Clinton's picture"))
        self.assertEqual(s._route_local_request.call_count, 1)

    def test_local_failure_still_does_not_fall_through_to_search(self):
        s = self.service
        s._route_local_request.return_value = (False, "")
        self.assertTrue(s._handle_uploaded_photo_transcript("Show Uploaded Photo"))
        s._emit_local_answer.assert_called_once()

    def test_semantic_tool_returns_status_not_image(self):
        s = self.service
        result = s._execute_show_uploaded_photo_tool()
        s._route_local_request.assert_called_once_with(LOCAL_PHOTO_TOOL)
        self.assertEqual(result, {"ok": True, "message": "Here is the uploaded photograph."})
        s._emit_local_answer.assert_not_called()

    def test_stop_during_local_failure_does_not_speak(self):
        s = self.service
        s._route_local_request.return_value = (False, "")
        s._stop_event.set()
        self.assertTrue(s._handle_uploaded_photo_transcript("Show Uploaded Photo"))
        s._emit_local_answer.assert_not_called()


if __name__ == "__main__":
    unittest.main()
