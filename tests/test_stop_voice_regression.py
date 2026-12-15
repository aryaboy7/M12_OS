"""Headless M12-001 regression checks. No Kivy window, API keys or audio device.

Load the actual class bodies from the replacement modules, supplying only
the small platform/service fakes needed for these lifecycle tests.
"""
import ast
import asyncio
import queue
import re
import tempfile
import threading
import time
import unicodedata
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]


def load_class(path, name, **globals_):
    source = ROOT / path
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name)
    namespace = dict(asyncio=asyncio, queue=queue, threading=threading,
                     time=time, re=re, unicodedata=unicodedata, **globals_)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"), namespace)
    return namespace[name]


class FakeClock:
    def __init__(self):
        self.pending = []

    def schedule_once(self, callback, delay=0):
        self.pending.append(callback)
        return Mock()

    def flush(self):
        while self.pending:
            self.pending.pop(0)(0)


class FakeRealtime:
    def __init__(self, **callbacks):
        self.callbacks = callbacks
        self.stopped = False

    def stop(self, *, permanent):
        assert permanent
        self.stopped = True
        return True

    def start_conversation(self, **kwargs):
        return not self.stopped


class StopVoiceTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.actions = load_class("services/ai_actions.py", "AIActions", Clock=self.clock)
        self.screen_type = load_class("screens/ai_screen.py", "AIScreen",
                                      Screen=object, Clock=self.clock,
                                      RealtimeVoiceService=FakeRealtime,
                                      AIActions=self.actions)
        self.screen = self.screen_type.__new__(self.screen_type)
        screen = self.screen
        screen._voice_generation = 0
        for attr in ("realtime_voice_active", "realtime_voice_connecting",
                     "realtime_answer_active", "realtime_local_speech_active",
                     "realtime_typed_request_active", "continuous_voice",
                     "voice_is_busy", "ai_is_busy", "speech_is_busy",
                     "control_mode"):
            setattr(screen, attr, False)
        screen.realtime_voice_service = None
        screen.voice_service = None
        screen.speech_queue = None
        for name in ("voice_btn", "send_btn", "clear_btn", "copy_btn", "back_btn",
                     "mode_btn", "language_btn", "voice_status"):
            setattr(screen, name, SimpleNamespace(text="", disabled=False))
        screen._hide_music_recording_popup = Mock()
        screen._hide_web_search_popup = Mock()
        screen._apply_realtime_status = Mock()
        screen._apply_realtime_text_delta = Mock()
        screen._apply_realtime_text_done = Mock()
        screen._apply_realtime_local_answer = Mock()
        screen._finish_realtime_local_answer = Mock()

    def test_stop_during_each_active_phase(self):
        for flag in ("realtime_voice_connecting", "realtime_voice_active",
                     "realtime_typed_request_active", "continuous_voice",
                     "voice_is_busy", "speech_is_busy"):
            with self.subTest(flag=flag):
                service = self.screen._get_realtime_service()
                setattr(self.screen, flag, True)
                self.screen.set_controls_enabled(False)
                self.assertFalse(self.screen.voice_btn.disabled)
                self.screen.start_voice_input()
                self.assertTrue(service.stopped)
                self.assertIsNone(self.screen.realtime_voice_service)
                self.assertEqual(self.screen.voice_btn.text, "Voice")
                self.assertFalse(getattr(self.screen, flag))

    def test_queued_callbacks_and_callbacks_arriving_after_stop_are_dropped(self):
        screen = self.screen
        service = screen._get_realtime_service()
        service.callbacks["on_text_delta"]("old queued audio text")
        screen._schedule_voice_callback(screen._finish_realtime_started)
        screen.stop_realtime_voice()
        service.callbacks["on_text_delta"]("old late audio text")
        service.callbacks["on_status"]("Listening...")
        service.callbacks["on_text_done"]("old answer")
        self.clock.flush()
        screen._apply_realtime_text_delta.assert_not_called()
        screen._apply_realtime_status.assert_not_called()
        screen._apply_realtime_text_done.assert_not_called()
        self.assertFalse(screen.realtime_voice_active)
        self.assertEqual(screen.voice_status.text, "Voice stopped")

    def test_old_callbacks_cannot_affect_new_session(self):
        screen = self.screen
        old = screen._get_realtime_service()
        screen.stop_realtime_voice()
        new = screen._get_realtime_service()
        self.assertIsNot(old, new)
        old.callbacks["on_text_delta"]("stale")
        new.callbacks["on_text_delta"]("new answer")
        self.clock.flush()
        screen._apply_realtime_text_delta.assert_called_once_with("new answer")

    def test_spoken_stop_uses_full_shutdown(self):
        screen = self.screen
        service = screen._get_realtime_service()
        screen.realtime_voice_active = True
        screen._apply_realtime_user_transcript("Please stop voice.")
        self.assertTrue(service.stopped)
        self.assertFalse(screen.realtime_voice_active)

    def test_control_stop_cancels_recording_and_drops_queued_tts(self):
        screen = self.screen
        screen.control_mode = True
        screen.continuous_voice = True
        screen.voice_is_busy = True
        local = Mock()
        screen.voice_service = local
        words = queue.Queue()
        words.put("unplayed audio")
        screen.speech_queue = words
        screen.start_voice_input()
        local.cancel_pending.assert_called_once()
        self.assertIsNone(words.get_nowait())
        self.assertTrue(words.empty())
        self.assertFalse(screen.continuous_voice)

    def test_spoken_action_calls_same_stop_handler(self):
        service = self.screen._get_realtime_service()
        self.actions.stop_voice(self.screen)
        self.assertTrue(service.stopped)

    def test_local_router_from_retired_session_does_not_execute(self):
        service = self.screen._get_realtime_service()
        self.screen.stop_realtime_voice()
        self.screen.ai_router = Mock()
        self.assertEqual(service.callbacks["on_local_request"]("Open Notes"), (True, ""))
        self.screen.ai_router.process_local.assert_not_called()


class ServiceShutdownTests(unittest.TestCase):
    def setUp(self):
        self.actions = load_class("services/ai_actions.py", "AIActions", Clock=FakeClock())
        self.rt = load_class("services/realtime_voice_service.py", "RealtimeVoiceService",
                             AIActions=self.actions, IS_ANDROID=False)
        s = self.rt.__new__(self.rt)
        self.service = s
        for n in ("_stop_event", "_retired", "_conversation_active", "_microphone_enabled",
                  "_ready_event", "_connected_event", "_assistant_speaking",
                  "_music_recognition_response_done", "_music_recognition_capture_started",
                  "_music_recognition_capture_done"):
            setattr(s, n, threading.Event())
        s._lifecycle_lock = threading.RLock()
        s._music_recognition_lock = threading.Lock()
        s._music_recognition_audio = bytearray(b"mic sample")
        s._music_recognition_capture_active = True
        s._music_recognition_waiting_for_ack = True
        s._microphone_queue = queue.Queue()
        s._speaker_queue = queue.Queue()
        s._thread = s._run_task = s._loop = None
        s._running = False
        s._conversation_active.set()
        s._microphone_enabled.set()
        s._connected_event.set()
        s._ready_event.set()
        def stop_audio():
            self.assertTrue(s._stop_event.is_set())
            self.assertFalse(s._conversation_active.is_set())
            self.assertFalse(s._microphone_enabled.is_set())
        s.stop_conversation = Mock(side_effect=stop_audio)

    def test_permanent_shutdown_blocks_delayed_start_and_output(self):
        s = self.service
        self.assertTrue(s.stop(permanent=True))
        s.stop_conversation.assert_called_once()
        self.assertFalse(s.start())
        self.assertFalse(s.send_text("late"))
        self.assertFalse(s.speak_local_answer("late"))
        s._queue_microphone_audio(b"late")
        s._queue_speaker_audio(b"late")
        self.assertTrue(s._microphone_queue.empty())
        self.assertTrue(s._speaker_queue.empty())
        self.assertFalse(s._music_recognition_audio)

    def test_stop_cancels_waiting_for_connection(self):
        s = self.service
        s._ready_event.clear()
        s._connected_event.clear()
        result = []
        worker = threading.Thread(target=lambda: result.append(s.wait_until_ready(20)))
        worker.start()
        s.stop(permanent=True)
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [False])

    def test_stop_cancels_async_connection_task(self):
        s = self.service
        entered = threading.Event()
        completed = threading.Event()
        async def connection():
            s._loop = asyncio.get_running_loop()
            s._run_task = asyncio.current_task()
            entered.set()
            try:
                await asyncio.sleep(20)
            finally:
                completed.set()
        def run():
            try:
                asyncio.run(connection())
            except asyncio.CancelledError:
                pass
        s._thread = threading.Thread(target=run)
        s._thread.start()
        self.assertTrue(entered.wait(1))
        self.assertTrue(s.stop(permanent=True))
        self.assertTrue(completed.is_set())
        self.assertFalse(s._thread.is_alive())

    def test_no_microphone_resume_after_stop(self):
        s = self.service
        s._start_microphone = Mock()
        s._stop_microphone = Mock()
        s.stop(permanent=True)
        self.assertFalse(s._apply_microphone_policy())
        s._start_microphone.assert_not_called()


class LocalVoiceShutdownTests(unittest.TestCase):
    def test_late_tts_generation_never_plays(self):
        voice = load_class("services/voice_service.py", "VoiceService",
                           IS_ANDROID=False, tempfile=tempfile, Path=Path)
        s = voice.__new__(voice)
        s._cancelled = threading.Event()
        s.playback_lock = threading.Lock()
        s.voice_answers_enabled = True
        s.stop_speaking = Mock()
        s.create_speech_file = Mock(side_effect=lambda *args: s.cancel_pending())
        s.play_audio_file = Mock()
        self.assertFalse(s.speak_text("do not play this"))
        s.play_audio_file.assert_not_called()

    def test_cancelled_recording_cannot_start_transcription(self):
        voice = load_class("services/voice_service.py", "VoiceService", IS_ANDROID=False)
        s = voice.__new__(voice)
        s._cancelled = threading.Event()
        s.stop_speaking = Mock()
        s.record_audio = Mock()
        s.transcribe_file = Mock()
        s.cancel_pending()
        self.assertFalse(s.speak_text("old answer"))
        with self.assertRaisesRegex(RuntimeError, "Voice stopped"):
            s.record_and_transcribe(duration=6)
        s.stop_speaking.assert_called_once()
        s.record_audio.assert_not_called()
        s.transcribe_file.assert_not_called()


if __name__ == "__main__":
    unittest.main()
