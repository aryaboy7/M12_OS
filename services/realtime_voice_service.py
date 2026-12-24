import asyncio
import concurrent.futures
import base64
import ctypes
import ctypes.util
import json
import logging
import os
import queue
import ssl
import subprocess
import certifi
import threading
import time
import wave
from pathlib import Path

from kivy.utils import platform as kivy_platform
from openai import AsyncOpenAI

from services.ai_actions import AIActions
from services.memory_manager import get_memory_manager
from services.api_key_manager import APIKeyManager
from services.music_recognition_service import MusicRecognitionService
from utils.config_manager import ConfigManager


# Prevent third-party networking libraries from logging sensitive
# request headers such as the OpenAI Authorization bearer token.
for logger_name in (
    "openai",
    "websockets",
    "websockets.client",
    "websockets.server",
    "httpx",
    "httpcore",
    "httpcore2",
):
    logging.getLogger(logger_name).setLevel(logging.WARNING)


IS_ANDROID = kivy_platform == "android"

if IS_ANDROID:
    # python-for-android may not expose Android's system CA store
    # correctly to Python/OpenSSL. Use certifi's bundled CA store.
    ca_bundle = certifi.where()
    os.environ["SSL_CERT_FILE"] = ca_bundle
    os.environ["REQUESTS_CA_BUNDLE"] = ca_bundle

    sd = None
    SOUNDDEVICE_AVAILABLE = False
    SOUNDDEVICE_ERROR = "PortAudio is not used on Android."
else:
    try:
        import sounddevice as sd
        SOUNDDEVICE_AVAILABLE = True
        SOUNDDEVICE_ERROR = ""
    except Exception as error:
        sd = None
        SOUNDDEVICE_AVAILABLE = False
        SOUNDDEVICE_ERROR = (
            f"{type(error).__name__}: {error}"
        )


BASE_DIR = Path(__file__).resolve().parent.parent
SETTINGS_FILE = BASE_DIR / "config" / "ai_settings.json"

DEFAULT_MODEL = "gpt-realtime-2"
DEFAULT_VOICE = "marin"

SAMPLE_RATE = 24000
CHANNELS = 1
SAMPLE_WIDTH = 2
INPUT_CHUNK_MS = 20
INPUT_FRAMES = int(
    SAMPLE_RATE * INPUT_CHUNK_MS / 1000
)

SDL_INIT_AUDIO = 0x00000010
AUDIO_S16LSB = 0x8010


class SDL_AudioSpec(ctypes.Structure):
    _fields_ = [
        ("freq", ctypes.c_int),
        ("format", ctypes.c_uint16),
        ("channels", ctypes.c_uint8),
        ("silence", ctypes.c_uint8),
        ("samples", ctypes.c_uint16),
        ("padding", ctypes.c_uint16),
        ("size", ctypes.c_uint32),
        ("callback", ctypes.c_void_p),
        ("userdata", ctypes.c_void_p),
    ]


class RealtimeVoiceService:
    """
    Standalone OpenAI Realtime speech-to-speech service for M12OS.

    Current responsibilities:
        - Maintain one Realtime WebSocket session.
        - Stream 24 kHz, mono, signed 16-bit PCM microphone audio.
        - Use OpenAI server VAD to detect speech turns.
        - Receive and play streamed 24 kHz PCM speech.
        - Receive response transcripts for the UI.
        - Support English, Russian, and automatic input transcription.
        - Reconnect automatically after network failures.
        - Shut down microphone, speaker, and WebSocket cleanly.

    This file can be tested independently before it is connected to
    screens/ai_screen.py.
    """

    LANGUAGE_NAMES = {
        "en": "English",
        "ru": "Russian",
        "auto": "Automatic",
    }

    def __init__(
        self,
        on_status=None,
        on_user_transcript=None,
        on_text_delta=None,
        on_text_done=None,
        on_speech_started=None,
        on_speech_stopped=None,
        on_local_request=None,
        on_local_answer=None,
        on_local_speech_done=None,
        on_error=None,
    ):
        settings = self.load_settings()

        api_key = APIKeyManager.get_api_key()

        if not api_key:
            raise RuntimeError(
                "OpenAI API key is not configured. "
                "Open Settings -> AI Setup."
            )

        self.model = str(
            settings.get(
                "realtime_model",
                DEFAULT_MODEL,
            )
        ).strip() or DEFAULT_MODEL

        self.voice = str(
            settings.get(
                "realtime_voice",
                DEFAULT_VOICE,
            )
        ).strip() or DEFAULT_VOICE

        self.language = self.normalize_language(
            settings.get(
                "voice_language",
                "en",
            )
        )

        self.instructions = str(
            settings.get(
                "realtime_instructions",
                (
                    "You are Ace, the M12 AI assistant. "
                    "Answer only the exact question asked. "
                    "Give a short, direct answer unless the user "
                    "explicitly requests more detail."
                ),
            )
        ).strip()

        self.speaker_echo_protection = bool(
            settings.get(
                "speaker_echo_protection",
                True,
            )
        )

        # Use the exact same persistent settings source as SettingsScreen.
        # On Android, ConfigManager resolves to private app storage.
        try:
            user_config = ConfigManager()
            self.speaker_echo_protection = bool(
                user_config.get(
                    "speaker_echo_protection",
                    self.speaker_echo_protection,
                )
            )
        except Exception:
            pass

        self.client = AsyncOpenAI(
            api_key=api_key,
            timeout=45.0,
            max_retries=0,
        )

        self.permanent_memory = (
            get_memory_manager()
        )

        self.on_status = on_status
        self.on_user_transcript = (
            on_user_transcript
        )
        self.on_text_delta = on_text_delta
        self.on_text_done = on_text_done
        self.on_speech_started = (
            on_speech_started
        )
        self.on_speech_stopped = (
            on_speech_stopped
        )
        self.on_local_request = on_local_request
        self.on_local_answer = on_local_answer
        self.on_local_speech_done = on_local_speech_done
        self.on_error = on_error

        self._thread = None
        self._loop = None
        self._connection = None

        self._stop_event = threading.Event()
        # A disposed instance must never be restarted by a delayed worker.
        self._retired = threading.Event()
        self._lifecycle_lock = threading.RLock()
        self._run_task = None
        self._connected_event = (
            threading.Event()
        )
        self._ready_event = threading.Event()
        self._conversation_active = (
            threading.Event()
        )
        # Keyboard and microphone requests share one Realtime connection.
        # In text-input mode the Realtime speaker remains available, while
        # normal microphone routing stays off except for an explicit Music
        # Recognition sample.
        self._text_input_mode = False
        self._assistant_speaking = (
            threading.Event()
        )

        self._microphone_enabled = threading.Event()
        self._echo_paused_microphone = False
        self._echo_resume_generation = 0
        self._echo_resume_lock = threading.Lock()

        # Local TTS can already be buffered at the Realtime server when
        # microphone capture is muted. Suppress completed transcripts while
        # local speech is active and briefly after it finishes.
        self._local_echo_suppress_until = 0.0

        self._speaker_timing_lock = threading.Lock()
        self._speaker_playback_until = 0.0

        self._send_queue = None
        self._microphone_queue = queue.Queue(
            maxsize=200
        )

        # Music Recognition uses the already-open Realtime microphone.
        # While capture is active, consecutive microphone PCM is diverted
        # from normal Realtime transcription into this exact 7-second sample.
        self._music_recognition_lock = threading.Lock()
        self._music_recognition_audio = bytearray()
        self._music_recognition_target_bytes = (
            SAMPLE_RATE
            * CHANNELS
            * SAMPLE_WIDTH
            * 7
        )
        self._music_recognition_capture_active = False
        self._music_recognition_request_active = False
        self._music_recognition_waiting_for_ack = False
        self._music_recognition_response_done = threading.Event()
        self._music_recognition_capture_started = threading.Event()
        self._music_recognition_capture_done = threading.Event()
        self._music_recognition_worker = None

        self._speaker_queue = queue.Queue(
            maxsize=400
        )

        self._input_stream = None
        self._output_stream = None
        self._speaker_thread = None

        # Native macOS full-duplex echo cancellation.
        # The Swift helper owns BOTH microphone and speaker when active.
        self._mac_aec_lock = threading.RLock()
        self._mac_aec_backend = None

        # Linux full-duplex echo cancellation. PipeWire exposes the
        # PulseAudio-compatible module-echo-cancel interface used here.
        # M12 temporarily routes its default input/output through the
        # WebRTC echo-cancel source/sink while Voice conversation is active.
        self._linux_aec_lock = threading.RLock()
        self._linux_aec_active = False
        self._linux_aec_module_id = None
        self._linux_aec_previous_source = ""
        self._linux_aec_previous_sink = ""

        self._android_sdl = None
        self._android_audio_record = None
        self._android_audio_track = None
        self._android_mic_thread = None
        self._android_mic_device = 0
        self._android_speaker_device = 0
        self._android_audio_lock = threading.Lock()

        # Android communication audio mode.
        # This helps the platform route full-duplex Voice through its
        # communication/VoIP processing path, including AEC where supported.
        self._android_audio_manager = None
        self._android_previous_audio_mode = None
        self._android_communication_mode_active = False

        self._last_error = ""
        self._running = False
        self._response_transcript = ""
        self._user_transcript = ""

        # One-response-per-turn protection. Realtime may occasionally
        # deliver a completed transcription event more than once.
        self._response_in_progress = False
        self._processed_transcript_ids = set()
        self._last_transcript_text = ""
        self._last_transcript_time = 0.0

        # M12-010: on Linux, an explicitly attached picture is the subject
        # of the next answer, not a request to download other images.
        self._focus_photo_questions = kivy_platform == "linux"
        self._photo_response_pending = False

        # Realtime function-tool state.
        self._pending_tool_followup = False

        # Short-lived web-search cache. Repeating essentially the same current
        # question within a few minutes should not require another network call.
        self._web_search_cache = {}
        self._web_search_cache_ttl = 300.0

        # Permit only one live web lookup per user turn. Realtime may decide
        # to call the same tool again while composing its follow-up answer;
        # reuse the first result instead of launching another network search.
        self._web_search_used_this_turn = False
        self._web_search_last_output = None

        # True only while Realtime is vocalizing an exact local-skill result.
        # Local result text is already rendered by AIScreen, so the generated
        # audio transcript must not create a duplicate AI message.
        self._local_speech_response = False

        self.reconnect_delay = 2.0
        self.max_reconnect_delay = 30.0

        # Reconnect diagnostics are intentionally throttled. A temporary
        # Wi-Fi/DNS outage can otherwise produce many identical UI errors
        # while the background reconnect loop is doing exactly what it should.
        self._last_connection_error_text = ""
        self._last_connection_error_time = 0.0
        self._connection_error_report_interval = 30.0

    @staticmethod
    def load_settings():
        defaults = {
            "provider": "OpenAI",
            "realtime_model": DEFAULT_MODEL,
            "realtime_voice": DEFAULT_VOICE,
            "voice_language": "en",
            "speaker_echo_protection": True,
            "realtime_instructions": (
                "You are Ace, the M12 AI assistant. "
                "Answer only the exact question asked. "
                "Give a short, direct answer unless the user "
                "explicitly requests more detail."
            ),
        }

        if not SETTINGS_FILE.exists():
            return defaults

        try:
            with SETTINGS_FILE.open(
                "r",
                encoding="utf-8",
            ) as file:
                loaded = json.load(file)

            if isinstance(
                loaded,
                dict,
            ):
                defaults.update(loaded)

        except (
            OSError,
            json.JSONDecodeError,
        ) as error:
            print(
                "Realtime settings error: "
                f"{type(error).__name__}: {error}"
            )

        return defaults

    @staticmethod
    def normalize_language(
        language,
    ):
        value = str(
            language
        ).strip().lower()

        aliases = {
            "english": "en",
            "en-us": "en",
            "en_us": "en",
            "russian": "ru",
            "ru-ru": "ru",
            "ru_ru": "ru",
            "automatic": "auto",
            "detect": "auto",
        }

        value = aliases.get(
            value,
            value,
        )

        if value not in {
            "en",
            "ru",
            "auto",
        }:
            return "auto"

        return value

    @property
    def is_running(self):
        return self._running

    @property
    def is_connected(self):
        return self._connected_event.is_set()

    @property
    def is_conversation_active(self):
        return self._conversation_active.is_set()

    @property
    def is_assistant_speaking(self):
        return self._assistant_speaking.is_set()

    @property
    def last_error(self):
        return self._last_error

    def set_language(
        self,
        language,
    ):
        """
        Set transcription language for the next connection.

        The session is restarted when it is already connected because
        Realtime session audio transcription settings are session-level.
        """
        normalized = self.normalize_language(
            language
        )

        changed = normalized != self.language
        self.language = normalized

        if changed and self.is_running:
            self.restart()

        return normalized

    def _refresh_echo_protection_setting(self):
        """
        Reload Speaker Echo Protection from the exact same ConfigManager
        used by SettingsScreen.

        On Android, ConfigManager reads/writes the private app storage
        settings.json file, so the live Realtime service sees the same value
        as the Settings button.
        """
        try:
            user_config = ConfigManager()
            self.speaker_echo_protection = bool(
                user_config.get(
                    "speaker_echo_protection",
                    True,
                )
            )
        except Exception as error:
            print(
                "Realtime echo setting reload error: "
                f"{type(error).__name__}: {error}"
            )

        return bool(
            self.speaker_echo_protection
        )

    def _should_microphone_be_enabled(self):
        """
        Return the single authoritative microphone decision.

        Rules:
            - Voice conversation inactive -> microphone OFF.
            - LOCAL result speaking -> microphone OFF.
            - AI speaking + Echo Protection ON -> microphone OFF.
            - AI speaking + Echo Protection OFF -> microphone ON (barge-in).
            - Otherwise -> microphone ON.
        """
        if (
            not self.is_connected
            or not self.is_conversation_active
            or self._stop_event.is_set()
        ):
            return False

        # A keyboard-only Realtime session must not listen to room audio.
        # Music Recognition is the one deliberate exception: its existing
        # microphone is enabled only while the fresh 7-second sample is
        # actively being captured.
        if (
            self._text_input_mode
            and not self._music_recognition_capture_active
        ):
            return False

        if self._local_speech_response:
            return False

        if (
            self._assistant_speaking.is_set()
            and self._refresh_echo_protection_setting()
        ):
            return False

        return True

    def _apply_microphone_policy(
        self,
        emit_status=False,
    ):
        """
        Apply the single authoritative microphone policy.

        No other code path should independently decide whether normal
        Realtime microphone capture is enabled.
        """
        with self._lifecycle_lock:
            should_enable = self._should_microphone_be_enabled()
            currently_enabled = self._microphone_enabled.is_set()

            if should_enable:
                self._echo_paused_microphone = False

                try:
                    self._start_microphone()
                except Exception as error:
                    self._report_error(
                        "Realtime microphone start failed",
                        error,
                    )
                    return False

                if emit_status and not currently_enabled:
                    self._emit_status(
                        "Realtime voice is listening."
                    )

                return True

            self._echo_paused_microphone = True

            if currently_enabled:
                # Android AudioRecord remains alive; captured samples are gated
                # by _microphone_enabled. Desktop capture is closed while muted.
                if IS_ANDROID:
                    self._microphone_enabled.clear()
                else:
                    self._stop_microphone()

                self._drain_queue(
                    self._microphone_queue
                )
                self._user_transcript = ""

            return False

    def _pause_microphone_for_assistant(self):
        """
        Compatibility wrapper.

        The actual microphone decision is owned by _apply_microphone_policy().
        """
        self._assistant_speaking.set()
        paused = not self._apply_microphone_policy()

        if paused:
            self._emit_status(
                "Ace speaking — microphone paused."
            )

        return paused

    def _schedule_microphone_resume_after_speaker(self):
        """
        Wait until speaker PCM is physically drained, then clear speaking
        state and re-apply the single microphone policy.
        """
        with self._echo_resume_lock:
            self._echo_resume_generation += 1
            generation = self._echo_resume_generation

        threading.Thread(
            target=self._resume_microphone_after_speaker_worker,
            args=(generation,),
            name="M12VoicePlaybackFinish",
            daemon=True,
        ).start()

    def _resume_microphone_after_speaker_worker(
        self,
        generation,
    ):
        quiet_started = None
        deadline = time.monotonic() + 30.0

        while (
            time.monotonic() < deadline
            and not self._stop_event.is_set()
        ):
            with self._echo_resume_lock:
                if generation != self._echo_resume_generation:
                    return

            with self._speaker_timing_lock:
                playback_until = self._speaker_playback_until

            playback_time_complete = (
                time.monotonic() >= playback_until
            )
            python_queue_empty = self._speaker_queue.empty()
            device_empty = True

            if IS_ANDROID:
                with self._android_audio_lock:
                    device_id = self._android_speaker_device
                    sdl = self._android_sdl

                if device_id and sdl is not None:
                    try:
                        device_empty = (
                            int(
                                sdl.SDL_GetQueuedAudioSize(
                                    device_id
                                )
                            )
                            == 0
                        )
                    except Exception:
                        device_empty = False

            if (
                playback_time_complete
                and python_queue_empty
                and device_empty
            ):
                if quiet_started is None:
                    quiet_started = time.monotonic()
                else:
                    quiet_required = 0.35

                    # macOS local-skill speech is played through a native
                    # AVAudioPlayerNode. The Python queue can be empty before
                    # Core Audio has physically finished the final scheduled
                    # buffer, so keep the microphone protected a little longer.
                    if (
                        kivy_platform == "macosx"
                        and self._local_speech_response
                    ):
                        quiet_required = 1.25

                    if (
                        time.monotonic() - quiet_started
                        >= quiet_required
                    ):
                        break
            else:
                quiet_started = None

            time.sleep(0.03)

        with self._echo_resume_lock:
            if generation != self._echo_resume_generation:
                return

        if self._stop_event.is_set():
            return

        was_local = self._local_speech_response

        self._assistant_speaking.clear()
        self._local_speech_response = False

        if was_local:
            self._local_echo_suppress_until = (
                time.monotonic() + 1.0
            )

        start_music_capture = False

        if was_local:
            with self._music_recognition_lock:
                if (
                    self._music_recognition_request_active
                    and self._music_recognition_waiting_for_ack
                ):
                    self._music_recognition_waiting_for_ack = False
                    self._music_recognition_audio.clear()
                    self._music_recognition_capture_done.clear()
                    self._music_recognition_capture_active = True
                    start_music_capture = True

        if start_music_capture:
            # Do not let any pre-capture microphone PCM reach Realtime.
            self._drain_queue(
                self._microphone_queue
            )

            self._emit_status(
                "Recording sample..."
            )
            print(
                "[Realtime] Recording sample..."
            )
            print(
                "[Realtime] Listening for music: 7 seconds"
            )

            # Start the existing Realtime microphone with no status overwrite.
            # Its callback now diverts PCM only to Music Recognition.
            self._apply_microphone_policy(
                emit_status=False,
            )
            self._music_recognition_capture_started.set()
        else:
            self._apply_microphone_policy(
                emit_status=True,
            )

        if was_local:
            self._emit_local_speech_done()

    def _acquire_android_wake_lock(
        self,
    ):
        """
        Keep Android CPU running while Realtime Voice is active.

        PARTIAL_WAKE_LOCK allows the display to turn off while
        preventing Android from suspending the Realtime session.
        """
        if not IS_ANDROID:
            return

        try:
            wake_lock = getattr(
                self,
                "_wake_lock",
                None,
            )

            if (
                wake_lock is not None
                and wake_lock.isHeld()
            ):
                return

            from jnius import autoclass

            PythonActivity = autoclass(
                "org.kivy.android.PythonActivity"
            )
            Context = autoclass(
                "android.content.Context"
            )
            PowerManager = autoclass(
                "android.os.PowerManager"
            )

            activity = PythonActivity.mActivity

            power_manager = (
                activity.getSystemService(
                    Context.POWER_SERVICE
                )
            )

            wake_lock = power_manager.newWakeLock(
                PowerManager.PARTIAL_WAKE_LOCK,
                "M12OS:RealtimeVoice",
            )

            wake_lock.acquire()

            self._wake_lock = wake_lock

            print(
                "[Realtime] Android wake lock acquired."
            )

        except Exception as error:
            print(
                "[Realtime] Android wake lock error: "
                f"{type(error).__name__}: {error}"
            )

    def _release_android_wake_lock(
        self,
    ):
        if not IS_ANDROID:
            return

        wake_lock = getattr(
            self,
            "_wake_lock",
            None,
        )

        if wake_lock is None:
            return

        try:
            if wake_lock.isHeld():
                wake_lock.release()

            print(
                "[Realtime] Android wake lock released."
            )

        except Exception as error:
            print(
                "[Realtime] Android wake lock release error: "
                f"{type(error).__name__}: {error}"
            )

        finally:
            self._wake_lock = None

    def start(
        self,
        wait_until_ready=False,
        timeout=20.0,
    ):
        """
        Start the background Realtime connection.
        """
        with self._lifecycle_lock:
            if self._retired.is_set():
                return False
            if self._thread is not None and self._thread.is_alive():
                if self._stop_event.is_set():
                    return False
            else:
                self._stop_event.clear()
                if self._retired.is_set():
                    self._stop_event.set()
                    return False
                self._connected_event.clear()
                self._ready_event.clear()
                self._last_error = ""

                # A new Realtime session must never inherit a completed/pending
                # local answer or transcript from the previous voice session.
                self._response_transcript = ""
                self._user_transcript = ""
                self._response_in_progress = False
                self._pending_tool_followup = False
                self._local_speech_response = False
                self._assistant_speaking.clear()
                self._echo_paused_microphone = False
                self._local_echo_suppress_until = 0.0
                self._processed_transcript_ids.clear()
                self._last_transcript_text = ""
                self._last_transcript_time = 0.0
                self._clear_audio_queues()

                self._thread = threading.Thread(
                    target=self._thread_main,
                    name="M12RealtimeVoice",
                    daemon=True,
                )

                self._thread.start()

        if wait_until_ready:
            return self.wait_until_ready(
                timeout=timeout
            )

        return True

    def wait_until_ready(self, timeout=20.0):
        deadline = time.monotonic() + max(0.1, float(timeout))
        while not self._stop_event.is_set() and not self._retired.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if self._ready_event.wait(min(0.1, remaining)):
                return self.is_connected and not self._stop_event.is_set()
        return False

    @staticmethod
    def _run_pactl(*args, timeout=3.0):
        """Run one pactl command and return stripped stdout."""
        completed = subprocess.run(
            ["pactl", *args],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        return completed.stdout.strip()

    def _setup_linux_aec(self):
        """
        Enable PipeWire/PulseAudio WebRTC echo cancellation for M12 Voice.

        Keep this sequence deliberately simple. The working Zorin test used
        one module load, a short settling period, then selected the virtual
        source and sink. Avoid querying PipeWire repeatedly while the echo
        module is still being created; some PipeWire/Pulse combinations can
        become unresponsive during that startup window.
        """
        if IS_ANDROID or kivy_platform != "linux":
            return False

        with self._linux_aec_lock:
            if self._linux_aec_active:
                return True

            previous_source = ""
            previous_sink = ""
            loaded_module_id = None

            try:
                previous_source = self._run_pactl(
                    "get-default-source"
                )
                previous_sink = self._run_pactl(
                    "get-default-sink"
                )

                # If the echo-cancel pair already exists, reuse it. Otherwise
                # load exactly one WebRTC echo-cancel module and give PipeWire
                # time to finish creating both virtual endpoints before any
                # further pactl request is made.
                sources = self._run_pactl(
                    "list", "short", "sources"
                )
                sinks = self._run_pactl(
                    "list", "short", "sinks"
                )

                have_source = "echo-cancel-source" in sources
                have_sink = "echo-cancel-sink" in sinks

                if not (have_source and have_sink):
                    loaded_module_id = self._run_pactl(
                        "load-module",
                        "module-echo-cancel",
                        "aec_method=webrtc",
                    )

                    # Important: do not poll pactl here. The manual Zorin
                    # test was stable when the module had time to settle.
                    time.sleep(1.0)

                # The tested full-duplex path requires BOTH endpoints.
                self._run_pactl(
                    "set-default-source",
                    "echo-cancel-source",
                )
                self._run_pactl(
                    "set-default-sink",
                    "echo-cancel-sink",
                )

                self._linux_aec_previous_source = previous_source
                self._linux_aec_previous_sink = previous_sink
                self._linux_aec_module_id = loaded_module_id
                self._linux_aec_active = True

                print(
                    "[Realtime] Linux WebRTC echo cancellation active."
                )
                return True

            except Exception as error:
                # Best-effort rollback if setup stopped halfway through.
                try:
                    if previous_source:
                        self._run_pactl(
                            "set-default-source", previous_source
                        )
                except Exception:
                    pass

                try:
                    if previous_sink:
                        self._run_pactl(
                            "set-default-sink", previous_sink
                        )
                except Exception:
                    pass

                if loaded_module_id:
                    try:
                        self._run_pactl(
                            "unload-module", loaded_module_id
                        )
                    except Exception:
                        pass

                print(
                    "[Realtime] Linux WebRTC echo cancellation unavailable: "
                    f"{type(error).__name__}: {error}"
                )
                return False

    def _teardown_linux_aec(self):
        """Restore Linux audio defaults and unload M12-owned AEC."""
        if IS_ANDROID or kivy_platform != "linux":
            return

        with self._linux_aec_lock:
            if not self._linux_aec_active:
                return

            previous_source = self._linux_aec_previous_source
            previous_sink = self._linux_aec_previous_sink
            module_id = self._linux_aec_module_id

            # Mark inactive first so repeated Stop calls are harmless.
            self._linux_aec_active = False
            self._linux_aec_previous_source = ""
            self._linux_aec_previous_sink = ""
            self._linux_aec_module_id = None

            try:
                if previous_source:
                    self._run_pactl(
                        "set-default-source", previous_source
                    )
            except Exception as error:
                print(
                    "[Realtime] Unable to restore Linux input: "
                    f"{type(error).__name__}: {error}"
                )

            try:
                if previous_sink:
                    self._run_pactl(
                        "set-default-sink", previous_sink
                    )
            except Exception as error:
                print(
                    "[Realtime] Unable to restore Linux output: "
                    f"{type(error).__name__}: {error}"
                )

            # Unload only a module that this RealtimeVoiceService loaded.
            # If echo-cancel already existed, leave the user's module alone.
            if module_id:
                try:
                    self._run_pactl(
                        "unload-module", module_id
                    )
                except Exception as error:
                    print(
                        "[Realtime] Unable to unload Linux echo cancel: "
                        f"{type(error).__name__}: {error}"
                    )

            print(
                "[Realtime] Linux audio defaults restored."
            )

    def _setup_android_communication_mode(
        self,
    ):
        """
        Put Android into the platform communication/VoIP audio mode.

        The microphone already uses VOICE_COMMUNICATION and
        AcousticEchoCanceler. MODE_IN_COMMUNICATION gives Android's audio
        framework and HAL the matching full-duplex communication context.
        """
        if not IS_ANDROID:
            return

        if self._android_communication_mode_active:
            return

        try:
            from jnius import autoclass

            PythonActivity = autoclass(
                "org.kivy.android.PythonActivity"
            )
            Context = autoclass(
                "android.content.Context"
            )
            AudioManager = autoclass(
                "android.media.AudioManager"
            )

            activity = PythonActivity.mActivity
            audio_manager = activity.getSystemService(
                Context.AUDIO_SERVICE
            )

            if audio_manager is None:
                raise RuntimeError(
                    "Android AudioManager is unavailable."
                )

            previous_mode = int(
                audio_manager.getMode()
            )

            audio_manager.setMode(
                int(AudioManager.MODE_IN_COMMUNICATION)
            )

            # Keep communication processing/AEC, but route playback through
            # the phone's loudspeaker instead of the earpiece.
            try:
                AudioDeviceInfo = autoclass(
                    "android.media.AudioDeviceInfo"
                )

                devices = (
                    audio_manager.getAvailableCommunicationDevices()
                )

                speaker_found = False

                for device in devices:
                    if int(device.getType()) == int(
                        AudioDeviceInfo.TYPE_BUILTIN_SPEAKER
                    ):
                        speaker_found = True
                        routed = bool(
                            audio_manager.setCommunicationDevice(
                                device
                            )
                        )

                        print(
                            "[Realtime] Android communication "
                            f"speaker route selected={routed}."
                        )
                        break

                if not speaker_found:
                    print(
                        "[Realtime] Android built-in communication "
                        "speaker device not found."
                    )

            except Exception as error:
                print(
                    "[Realtime] Android speaker routing unavailable: "
                    f"{type(error).__name__}: {error}"
                )

            current_mode = int(
                audio_manager.getMode()
            )

            self._android_audio_manager = audio_manager
            self._android_previous_audio_mode = previous_mode
            self._android_communication_mode_active = True

            print(
                "[Realtime] Android audio mode: "
                f"{previous_mode} -> {current_mode} "
                "(MODE_IN_COMMUNICATION)."
            )

        except Exception as error:
            self._android_audio_manager = None
            self._android_previous_audio_mode = None
            self._android_communication_mode_active = False

            print(
                "[Realtime] Unable to enable Android "
                "MODE_IN_COMMUNICATION: "
                f"{type(error).__name__}: {error}"
            )


    def _restore_android_audio_mode(
        self,
    ):
        """
        Restore the Android audio mode that existed before Voice started.
        """
        if not IS_ANDROID:
            return

        if not self._android_communication_mode_active:
            return

        audio_manager = self._android_audio_manager
        previous_mode = self._android_previous_audio_mode

        self._android_audio_manager = None
        self._android_previous_audio_mode = None
        self._android_communication_mode_active = False

        if audio_manager is None or previous_mode is None:
            return

        try:
            try:
                audio_manager.clearCommunicationDevice()
            except Exception:
                pass

            audio_manager.setMode(
                int(previous_mode)
            )

            print(
                "[Realtime] Android audio mode restored "
                f"to {int(previous_mode)}."
            )

        except Exception as error:
            print(
                "[Realtime] Unable to restore Android audio mode: "
                f"{type(error).__name__}: {error}"
            )


    def _start_android_voice_foreground_service(
        self,
    ):
        """
        Start the native Android microphone foreground service.

        Use an explicit Android component name instead of pyjnius.autoclass()
        for the application-defined service class. Android resolves the
        component from the installed APK even when the class lives in a
        secondary dex file.
        """
        if not IS_ANDROID:
            return True

        try:
            from jnius import autoclass

            PythonActivity = autoclass(
                "org.kivy.android.PythonActivity"
            )
            Intent = autoclass(
                "android.content.Intent"
            )
            BuildVersion = autoclass(
                "android.os.Build$VERSION"
            )

            activity = PythonActivity.mActivity

            intent = Intent()
            intent.setClassName(
                activity.getPackageName(),
                "com.m12os.m12os.VoiceForegroundService",
            )

            if int(BuildVersion.SDK_INT) >= 26:
                activity.startForegroundService(
                    intent
                )
            else:
                activity.startService(
                    intent
                )

            print(
                "[Realtime] Android Voice foreground service started."
            )
            return True

        except Exception as error:
            print(
                "[Realtime] Android Voice foreground service start error: "
                f"{type(error).__name__}: {error}"
            )
            return False

    def _stop_android_voice_foreground_service(
        self,
    ):
        """
        Stop the native Android microphone foreground service.
        """
        if not IS_ANDROID:
            return

        try:
            from jnius import autoclass

            PythonActivity = autoclass(
                "org.kivy.android.PythonActivity"
            )
            Intent = autoclass(
                "android.content.Intent"
            )

            activity = PythonActivity.mActivity

            intent = Intent()
            intent.setClassName(
                activity.getPackageName(),
                "com.m12os.m12os.VoiceForegroundService",
            )

            activity.stopService(
                intent
            )

            print(
                "[Realtime] Android Voice foreground service stopped."
            )

        except Exception as error:
            print(
                "[Realtime] Android Voice foreground service stop error: "
                f"{type(error).__name__}: {error}"
            )

    def start_conversation(
        self,
        timeout=20.0,
    ):
        """
        Connect and begin microphone streaming.

        Server VAD detects when the user starts and stops speaking.
        """
        if not self.start(
            wait_until_ready=True,
            timeout=timeout,
        ):
            raise RuntimeError(
                "Realtime connection is not ready. "
                f"{self._last_error}"
            )

        with self._lifecycle_lock:
            if self._stop_event.is_set() or self._retired.is_set():
                return False
            self._start_android_voice_foreground_service()
            self._clear_audio_queues()
            self._text_input_mode = False

            self._acquire_android_wake_lock()
            self._setup_android_communication_mode()

            # Mark the conversation active before starting audio threads.
            # The speaker worker checks this flag immediately; starting it
            # first caused the thread to exit before any audio arrived.
            self._conversation_active.set()

            try:
                self._setup_linux_aec()
                self._start_speaker()
                self._apply_microphone_policy()

            except Exception:
                self._conversation_active.clear()
                self._stop_microphone()
                self._stop_speaker()
                self._teardown_linux_aec()
                self._restore_android_audio_mode()
                self._release_android_wake_lock()
                raise

            self._emit_status(
                "Realtime voice is listening."
            )

            return True

    def start_text_session(
        self,
        timeout=20.0,
    ):
        """
        Connect Realtime for keyboard input without normal room listening.

        The same Realtime session, tools, speaker, and conversation context
        are used for typed and spoken requests. The microphone stays off for
        ordinary typed turns and is enabled only when Music Recognition
        explicitly records its fresh 7-second sample.
        """
        if not self.start(
            wait_until_ready=True,
            timeout=timeout,
        ):
            raise RuntimeError(
                "Realtime connection is not ready. "
                f"{self._last_error}"
            )

        with self._lifecycle_lock:
            if self._stop_event.is_set() or self._retired.is_set():
                return False
            self._clear_audio_queues()
            self._text_input_mode = True
            self._conversation_active.set()

            try:
                self._start_speaker()
                self._apply_microphone_policy()

            except Exception:
                self._conversation_active.clear()
                self._text_input_mode = False
                self._stop_microphone()
                self._stop_speaker()
                raise

            self._emit_status(
                "Realtime text is ready."
            )

            return True

    def pause_listening(
        self,
    ):
        """
        Temporarily pause microphone input while keeping Realtime connected.
        """
        self._conversation_active.clear()
        self._microphone_enabled.clear()
        self._stop_microphone()
        self._drain_queue(
            self._microphone_queue
        )
        self._user_transcript = ""

        self._emit_status(
            "Realtime paused."
        )

    def resume_listening(self):
        """Resume the continuous speech-to-speech conversation."""
        return self.start_conversation()

    def stop_conversation(
        self,
    ):
        """
        Stop microphone and speaker but keep WebSocket connected.
        """
        with self._lifecycle_lock:
            self._conversation_active.clear()
            self._text_input_mode = False
            self._assistant_speaking.clear()
            self._local_speech_response = False
            self._echo_paused_microphone = False

            with self._echo_resume_lock:
                self._echo_resume_generation += 1

            self._microphone_enabled.clear()

            self._stop_microphone()
            self._stop_speaker()
            self._clear_audio_queues()
            self._teardown_linux_aec()
            self._restore_android_audio_mode()

            self._release_android_wake_lock()
            self._stop_android_voice_foreground_service()

            # Drop all transient turn state when Voice is stopped. Conversation
            # memory remains intact, but the last local answer (for example a
            # Contacts result) must not be replayed when Voice starts again.
            self._response_transcript = ""
            self._user_transcript = ""
            self._response_in_progress = False
            self._photo_response_pending = False
            self._pending_tool_followup = False
            self._local_speech_response = False
            self._local_echo_suppress_until = 0.0
            self._processed_transcript_ids.clear()
            self._last_transcript_text = ""
            self._last_transcript_time = 0.0

            self._emit_status(
                "Realtime voice stopped."
            )

    def stop(self, timeout=6.0, *, permanent=False):
        """Close capture, playback and the socket; optionally retire this instance."""
        if permanent:
            self._retired.set()
        # Gate capture and responses before waiting on any audio or network I/O.
        self._stop_event.set()
        self._conversation_active.clear()
        self._microphone_enabled.clear()
        with self._music_recognition_lock:
            self._music_recognition_capture_active = False
            self._music_recognition_waiting_for_ack = False
            self._music_recognition_audio.clear()
        self._music_recognition_response_done.set()
        self._music_recognition_capture_started.set()
        self._music_recognition_capture_done.set()

        loop = self._loop
        task = self._run_task
        if loop is not None and task is not None:
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass

        self.stop_conversation()

        thread = self._thread
        if (thread is not None and thread.is_alive()
                and thread is not threading.current_thread()):
            thread.join(timeout=max(0.1, float(timeout)))

        self._connected_event.clear()
        self._ready_event.clear()
        return thread is None or not thread.is_alive()

    def restart(
        self,
    ):
        active = self.is_conversation_active
        text_input_mode = bool(self._text_input_mode)
        self.stop()
        time.sleep(0.2)
        self.start(
            wait_until_ready=True,
            timeout=20.0,
        )

        if active:
            if text_input_mode:
                self.start_text_session()
            else:
                self.start_conversation()

    def send_text(
        self,
        text,
        timeout=10.0,
        *,
        image_url=None,
        respond=True,
    ):
        """
        Send text and an optional image through the same Realtime session.
        """
        if self._stop_event.is_set() or self._retired.is_set():
            return False

        message = str(text).strip()

        if not message:
            return False
        if image_url is not None:
            self._validate_image_url(image_url)
        elif not respond:
            raise ValueError("A photo is required for a context-only message.")

        if not self.is_conversation_active:
            self.start_text_session(
                timeout=timeout
            )
        elif not self.is_running:
            self.start(
                wait_until_ready=True,
                timeout=timeout,
            )

        if not self.wait_until_ready(
            timeout=timeout
        ):
            raise RuntimeError(
                "Realtime connection is not ready. "
                f"{self._last_error}"
            )

        if self._stop_event.is_set() or self._retired.is_set():
            return False
        loop = self._loop

        if (
            loop is None
            or not loop.is_running()
            or self._send_queue is None
        ):
            raise RuntimeError(
                "Realtime event loop is not available."
            )

        # For a photo, wait until its item has actually been sent to the
        # WebSocket before clearing the preview or enabling the microphone.
        request = {"type": "text", "text": message}
        completion = None
        if image_url is not None:
            completion = concurrent.futures.Future()
            request.update(image_url=image_url, respond=bool(respond), completion=completion)

        future = asyncio.run_coroutine_threadsafe(self._send_queue.put(request), loop)
        try:
            future.result(timeout=max(1.0, float(timeout)))
            if completion is not None:
                deadline = time.monotonic() + max(1.0, float(timeout))
                while not self._stop_event.is_set() and not self._retired.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Photo send timed out.")
                    try:
                        return bool(completion.result(timeout=min(0.1, remaining)))
                    except concurrent.futures.TimeoutError:
                        continue
                return False
            return True
        finally:
            if not future.done():
                future.cancel()
            if completion is not None and not completion.done():
                completion.cancel()

    @staticmethod
    def _validate_image_url(image_url):
        # The picker converts all supported input formats to a bounded JPEG.
        prefix = "data:image/jpeg;base64,"
        limit = 5 * 1024 * 1024
        if not isinstance(image_url, str) or not image_url.startswith(prefix):
            raise ValueError("Expected a prepared JPEG attachment.")
        payload = image_url[len(prefix):]
        if len(payload) > ((limit + 2) // 3) * 4:
            raise ValueError("Photo is too large.")
        try:
            decoded = base64.b64decode(payload, validate=True)
        except Exception:
            raise ValueError("Invalid photo attachment.") from None
        if not 3 < len(decoded) <= limit or not decoded.startswith(b"\xff\xd8\xff"):
            raise ValueError("Invalid JPEG attachment.")

    def start_conversation_with_photo(self, image_url, timeout=20.0):
        """Send the explicitly approved image before enabling room listening."""
        if self._stop_event.is_set() or self._retired.is_set():
            return False
        if self.is_conversation_active and not self._text_input_mode:
            raise RuntimeError("Stop the current Voice session before asking about a photo.")
        if not self.send_text(
            "The user is attaching this photo and will ask a spoken question about it.",
            timeout=timeout, image_url=image_url, respond=False,
        ):
            return False
        # send_text used a mic-off session. The ordered WebSocket item is
        # now sent; only this explicit Ask by Voice action enables the mic.
        if self._stop_event.is_set() or self._retired.is_set():
            return False
        return self.start_conversation(timeout=timeout)

    def speak_local_answer(
        self,
        text,
        timeout=10.0,
    ):
        """
        Speak a local-skill result through the existing Realtime voice.

        No VoiceService/TTS engine is used. The response is created outside
        the normal AI conversation so local text does not become a new user
        prompt or alter conversational reasoning context.
        """
        if self._stop_event.is_set() or self._retired.is_set():
            return False

        message = str(text or "").strip()

        if not message:
            return False

        if not self.is_running:
            self.start(
                wait_until_ready=True,
                timeout=timeout,
            )

        if not self.wait_until_ready(
            timeout=timeout
        ):
            raise RuntimeError(
                "Realtime connection is not ready. "
                f"{self._last_error}"
            )

        if self._stop_event.is_set() or self._retired.is_set():
            return False
        loop = self._loop

        if (
            loop is None
            or not loop.is_running()
            or self._send_queue is None
        ):
            raise RuntimeError(
                "Realtime event loop is not available."
            )

        future = asyncio.run_coroutine_threadsafe(
            self._send_queue.put(
                {
                    "type": "local_speech",
                    "text": message,
                }
            ),
            loop,
        )

        future.result(
            timeout=max(
                1.0,
                float(timeout),
            )
        )

        return True

    def cancel_response(
        self,
    ):
        """
        Immediately cancel the current assistant response.

        Clear both Python-side queued PCM and Android SDL audio that has
        already been handed to the native speaker device.
        """
        self._assistant_speaking.clear()

        # Drop PCM still waiting in Python.
        self._drain_queue(
            self._speaker_queue
        )

        with self._speaker_timing_lock:
            self._speaker_playback_until = 0.0

        # On Android, draining the Python queue is not enough. PCM may
        # already be buffered by AudioTrack and will continue playing unless
        # the native stream buffer is flushed explicitly.
        if IS_ANDROID:
            try:
                self._flush_android_speaker_audio()

            except Exception as error:
                print(
                    "[Realtime] Unable to clear Android speaker queue: "
                    f"{type(error).__name__}: {error}"
                )

        loop = self._loop
        connection = self._connection

        if (
            loop is None
            or connection is None
            or not loop.is_running()
        ):
            self._response_in_progress = False
            self._response_transcript = ""
            return False

        try:
            future = (
                asyncio.run_coroutine_threadsafe(
                    connection.send(
                        {
                            "type": "response.cancel",
                        }
                    ),
                    loop,
                )
            )
            future.result(timeout=3.0)

            self._response_in_progress = False
            self._response_transcript = ""
            return True

        except Exception:
            self._response_in_progress = False
            self._response_transcript = ""
            return False

    def pause_microphone_for_local_answer(self):
        """
        Mark LOCAL speech active and apply the common microphone policy.
        LOCAL speech always disables microphone routing to prevent self-loop.
        """
        self._local_speech_response = True
        self._assistant_speaking.set()
        self._local_echo_suppress_until = float("inf")

        self._apply_microphone_policy()

    def resume_microphone_after_local_answer(self):
        """
        Compatibility wrapper for callers that explicitly finish LOCAL speech.
        Normal Realtime output now resumes through the playback-drain worker.
        """
        self._local_speech_response = False
        self._assistant_speaking.clear()
        self._local_echo_suppress_until = (
            time.monotonic() + 1.0
        )

        self._apply_microphone_policy(
            emit_status=True,
        )

    def _thread_main(
        self,
    ):
        self._running = True

        try:
            asyncio.run(
                self._run()
            )

        except asyncio.CancelledError:
            pass
        except Exception as error:
            self._report_error(
                "Realtime thread failed",
                error,
            )

        finally:
            self._running = False
            self._connected_event.clear()
            self._ready_event.clear()
            self._connection = None
            self._loop = None
            self._run_task = None

    async def _run(
        self,
    ):
        self._loop = asyncio.get_running_loop()
        self._run_task = asyncio.current_task()
        self._send_queue = asyncio.Queue()

        delay = self.reconnect_delay

        while not self._stop_event.is_set():
            try:
                await self._connect_and_run()
                delay = self.reconnect_delay

            except asyncio.CancelledError:
                break

            except Exception as error:
                self._connected_event.clear()
                self._ready_event.clear()
                self._connection = None

                # A failed socket can leave turn/audio state marked active.
                # Reset only transient Realtime state; keep the user's
                # conversation/listening preference so reconnect can resume.
                self._response_in_progress = False
                self._photo_response_pending = False
                self._pending_tool_followup = False
                self._assistant_speaking.clear()
                self._echo_paused_microphone = False
                self._microphone_enabled.clear()
                self._clear_audio_queues()

                error_text = (
                    f"{type(error).__name__}: {error}"
                ).strip()
                now = time.monotonic()

                should_report = (
                    error_text != self._last_connection_error_text
                    or (
                        now - self._last_connection_error_time
                        >= self._connection_error_report_interval
                    )
                )

                if should_report:
                    self._last_connection_error_text = error_text
                    self._last_connection_error_time = now
                    self._report_error(
                        "Realtime connection error",
                        error,
                    )
                else:
                    print(
                        "[Realtime] Repeated connection error suppressed: "
                        + error_text
                    )

                if self._stop_event.is_set():
                    break

                self._emit_status(
                    (
                        "Realtime disconnected. "
                        f"Reconnecting in {delay:.1f} seconds..."
                    )
                )

                # Sleep in short intervals so Stop/Restart does not have to
                # wait for the full reconnect backoff.
                wait_until = time.monotonic() + delay
                while (
                    not self._stop_event.is_set()
                    and time.monotonic() < wait_until
                ):
                    await asyncio.sleep(0.2)

                if self._stop_event.is_set():
                    break

                delay = min(
                    delay * 2.0,
                    self.max_reconnect_delay,
                )

    async def _restore_session_memory(
        self,
        connection,
    ):
        """
        Restore recent persistent M12 AI conversation turns into a newly
        created OpenAI Realtime conversation without generating a response.

        The Realtime server conversation belongs to one WebSocket connection.
        When Android backgrounding, a network interruption, or an explicit
        Voice restart creates a new connection, replay the bounded
        AISessionMemory history so short follow-ups such as "Done" still have
        the conversational context that existed before the reconnect.
        """
        try:
            from services.ai_session_memory import (
                get_ai_session_memory,
            )

            memory = get_ai_session_memory()
            messages = memory.get_openai_messages(
                limit=20,
                include_system=False,
            )

            restored = 0

            for message in messages:
                role = str(
                    message.get(
                        "role",
                        "",
                    )
                ).strip().lower()

                content = str(
                    message.get(
                        "content",
                        "",
                    )
                ).strip()

                if not content:
                    continue

                if role == "user":
                    content_type = "input_text"
                elif role == "assistant":
                    content_type = "output_text"
                else:
                    continue

                await connection.conversation.item.create(
                    item={
                        "type": "message",
                        "role": role,
                        "content": [
                            {
                                "type": content_type,
                                "text": content,
                            }
                        ],
                    }
                )

                restored += 1

            if restored:
                print(
                    "[Realtime] Restored "
                    f"{restored} conversation message(s)."
                )

        except Exception as error:
            # Conversation restoration is best-effort. A damaged or
            # incompatible local memory item must never prevent Voice from
            # connecting and listening normally.
            print(
                "[Realtime] Conversation restore failed: "
                f"{type(error).__name__}: {error}"
            )

    async def _connect_and_run(
        self,
    ):
        self._emit_status(
            "Connecting to OpenAI Realtime..."
        )

        ssl_context = ssl.create_default_context(
            cafile=certifi.where()
        )

        async with self.client.realtime.connect(
            model=self.model,
            websocket_connection_options={
                "ssl": ssl_context,
            },
        ) as connection:
            if self._stop_event.is_set():
                return
            self._connection = connection

            await connection.session.update(
                session=self._session_configuration()
            )

            # A new WebSocket starts with an empty server-side conversation.
            # Restore M12's bounded persistent session memory before accepting
            # the next user turn so reconnects preserve conversational context.
            await self._restore_session_memory(
                connection
            )

            if self._stop_event.is_set():
                return
            self._connected_event.set()
            self._ready_event.set()
            self._last_error = ""
            self._last_connection_error_text = ""
            self._last_connection_error_time = 0.0

            # If voice conversation was active before a network interruption,
            # resume microphone streaming automatically on the new socket.
            if self._conversation_active.is_set():
                self._drain_queue(
                    self._microphone_queue
                )
                self._apply_microphone_policy()

            self._emit_status(
                "Realtime connected."
            )

            if self._conversation_active.is_set():
                self._emit_status(
                    "Realtime text is ready."
                    if self._text_input_mode
                    else "Realtime voice is listening."
                )

            receiver_task = asyncio.create_task(
                self._receive_events(
                    connection
                )
            )

            sender_task = asyncio.create_task(
                self._send_events(
                    connection
                )
            )

            microphone_task = asyncio.create_task(
                self._send_microphone_audio(
                    connection
                )
            )

            stop_task = asyncio.create_task(
                self._wait_for_stop()
            )

            done, pending = await asyncio.wait(
                {
                    receiver_task,
                    sender_task,
                    microphone_task,
                    stop_task,
                },
                return_when=(
                    asyncio.FIRST_COMPLETED
                ),
            )

            for task in pending:
                task.cancel()

            await asyncio.gather(
                *pending,
                return_exceptions=True,
            )

            for task in done:
                exception = task.exception()

                if exception is not None:
                    raise exception

    def _current_instructions(
        self,
    ):
        """
        Build Realtime instructions with the latest permanent memory.
        """
        try:
            self.permanent_memory.load()

            memory_context = (
                self.permanent_memory.get_prompt_context(
                    limit=50
                )
            )
        except Exception as error:
            print(
                "Realtime permanent-memory error: "
                f"{type(error).__name__}: {error}"
            )
            memory_context = ""

        instructions = self.instructions

        # The language selected on the AI screen controls BOTH
        # transcription and the assistant's spoken Realtime answer.
        if self.language == "en":
            instructions += (
                "\n\nLANGUAGE RULE: "
                "Always answer in English only, even when the user speaks "
                "Russian or another language. Understand the user's question, "
                "but translate your answer into natural American English. "
                "Do not answer in Russian unless the selected voice language "
                "is changed to Russian."
            )
        elif self.language == "ru":
            instructions += (
                "\n\nLANGUAGE RULE: "
                "Always answer in Russian only, even when the user speaks "
                "English or another language. Understand the user's question, "
                "but answer in natural Russian."
            )
        else:
            instructions += (
                "\n\nLANGUAGE RULE: "
                "Automatic language mode is selected. Answer in the same "
                "language used by the user for the current request."
            )

        instructions += (
            "\n\nWEB SEARCH RULE: "
            "Call web_search only when the LATEST user turn itself asks for "
            "current or changing factual information, or is a clear follow-up "
            "that continues an immediately active current-information request. "
            "Examples that require web search include weather, weather forecasts, "
            "current news, today's events, current conditions, current prices, "
            "current office-holders, and recent developments. Never answer a "
            "weather or forecast question from memory. For a clear follow-up, "
            "resolve the needed subject, location, and date from conversation "
            "and send a standalone query. Do NOT call web_search merely because "
            "earlier conversation discussed current information. Statements, "
            "acknowledgements, opinions, corrections, meta-conversation, or "
            "utterances such as 'Это не обсуждается', 'понятно', 'спасибо', "
            "'что случилось?', or similar conversational remarks must be "
            "answered directly unless they independently ask for current facts. "
            "Never delay a required search until a later user turn."
        )

        instructions += (
            "\n\nUPLOADED PHOTO RULE: If the user asks to redisplay their own attached "
            "or previously uploaded photograph, call show_uploaded_photo. Never replace "
            "their photo with a public search result or infer a search subject from it. "
            "For questions about what the photo shows, answer normally. Public subject "
            "pictures still use show_images."
        )

        if memory_context:
            instructions += (
                "\n\n"
                + memory_context
                + "\n\nUse these facts when relevant. "
                "Do not say that you are reading memory."
            )

        return instructions

    def _session_configuration(
        self,
    ):
        input_configuration = {
            "format": {
                "type": "audio/pcm",
                "rate": SAMPLE_RATE,
            },
            "noise_reduction": {
                "type": "near_field",
            },
            "turn_detection": {
                "type": "server_vad",
                "threshold": 0.5,
                "prefix_padding_ms": 300,
                "silence_duration_ms": 1200,
                "create_response": False,
                "interrupt_response": True,
            },
        }

        if self.language != "auto":
            input_configuration[
                "transcription"
            ] = {
                "model": (
                    "gpt-4o-mini-transcribe"
                ),
                "language": self.language,
            }
        else:
            input_configuration[
                "transcription"
            ] = {
                "model": (
                    "gpt-4o-mini-transcribe"
                ),
            }

        return {
            "type": "realtime",
            "model": self.model,
            "output_modalities": [
                "audio",
            ],
            "instructions": self._current_instructions(),
            "tools": [
                {
                    "type": "function",
                    "name": "show_images",
                    "description": (
                        "Search the public internet and display pictures of external subjects. "
                        "Never use this tool to redisplay the user's attached, uploaded, or "
                        "captured photo; use show_uploaded_photo instead. "
                        "Pass clean public subject names only."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "subjects": {
                                "type": "array",
                                "items": {"type": "string"},
                                "minItems": 1,
                                "maxItems": 8,
                                "description": (
                                    "Exact subjects whose pictures should be "
                                    "displayed, one subject per array item."
                                ),
                            },
                        },
                        "required": ["subjects"],
                        "additionalProperties": False,
                    },
                },
                {
                    "type": "function",
                    "name": "show_uploaded_photo",
                    "description": (
                        "Display the most recent photograph the user uploaded in this "
                        "conversation, without searching the internet or sending the photo again. "
                        "Use for requests like 'Show Uploaded Photo' or 'покажи загруженную фотографию'. "
                        "Do not use for image analysis or public subjects."
                    ),
                    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
                },
                {
                    "type": "function",
                    "name": "web_search",
                    "description": (
                        "Search the live internet for current, recent, changing, "
                        "or hard-to-find factual information. Call this tool only "
                        "when the latest user turn itself requests current or "
                        "changing facts, or is a clear follow-up to an immediately "
                        "active current-information request. Weather, forecasts, "
                        "current news, today's events, current conditions, current "
                        "prices, current office-holders, and recent developments "
                        "require this tool on the same turn. Never answer weather "
                        "or forecast questions from memory. For a clear follow-up, "
                        "resolve omitted location, subject, and date from the "
                        "conversation and make the query fully standalone. Do not "
                        "call this tool because an older turn happened to discuss "
                        "current information. Do not use it for acknowledgements, "
                        "statements, opinions, corrections, meta-conversation, "
                        "ordinary timeless questions, or questions about why the "
                        "assistant just behaved a certain way."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {
                                "type": "string",
                                "description": (
                                    "A concise standalone web search question."
                                ),
                            },
                        },
                        "required": ["query"],
                        "additionalProperties": False,
                    },
                },
                {
                    "type": "function",
                    "name": "recognize_music",
                    "description": (
                        "Identify music that is currently audible around the "
                        "M12 device by title or artist. Whenever the user's "
                        "current request clearly asks to identify a song, piece "
                        "of music, track, artist, or title from what is playing "
                        "now, you MUST call this tool instead of answering the "
                        "question directly. Natural, informal, grammatically "
                        "imperfect, or imperfectly transcribed speech still "
                        "qualifies when the music-identification meaning is "
                        "clear. Do not infer music identification from a vague "
                        "general question that has no clear music meaning. Call "
                        "the tool immediately and silently; do not speak an "
                        "acknowledgement, preamble, or explanation before the "
                        "tool call. M12 will speak its own single listening "
                        "acknowledgement after the tool call. Do not use this "
                        "tool merely to report which local file the M12 Music "
                        "player is already playing."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                },
                {
                    "type": "function",
                    "name": "get_current_time",
                    "description": (
                        "Get the current local clock time from the M12 device. "
                        "Call this tool only when the latest user request has "
                        "current clock time itself as the primary information "
                        "being requested. Do not infer a time request merely "
                        "from the grammar or shape of the sentence, from vague "
                        "references, or from earlier conversation context. If "
                        "current clock time is not clearly the requested answer, "
                        "do not call this tool."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                },
                {
                    "type": "function",
                    "name": "control_timer",
                    "description": (
                        "Control the existing M12 Timer. Use this tool when the "
                        "user asks to start/set, pause, resume, stop/cancel, reset, "
                        "or ask how much time remains on the countdown timer. "
                        "Use action=status for remaining-time questions; report the "
                        "actual result from the tool, never guess. For start, convert the requested duration to total "
                        "seconds yourself, regardless of the user's language."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "action": {
                                "type": "string",
                                "enum": ["start", "pause", "resume", "stop", "reset", "status"],
                            },
                            "seconds": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 86399,
                                "description": (
                                    "Total countdown duration in seconds."
                                ),
                            },
                        },
                        "required": ["action"],
                        "additionalProperties": False,
                    },
                },
            ],
            "tool_choice": "auto",
            "audio": {
                "input": input_configuration,
                "output": {
                    "format": {
                        "type": "audio/pcm",
                        "rate": SAMPLE_RATE,
                    },
                    "voice": self.voice,
                    "speed": 1.0,
                },
            },
        }

    async def _send_events(
        self,
        connection,
    ):
        while not self._stop_event.is_set():
            request = await self._send_queue.get()

            if request is None or self._stop_event.is_set():
                break

            if request.get("type") == "text":
                completion = request.get("completion")
                if completion is not None and not completion.set_running_or_notify_cancel():
                    continue
                try:
                    await self._send_text_request(
                        connection=connection,
                        text=request.get("text", ""),
                        image_url=request.get("image_url"),
                        respond=request.get("respond", True),
                    )
                    if completion is not None and not completion.done():
                        completion.set_result(not self._stop_event.is_set())
                except BaseException as error:
                    if completion is not None and not completion.done():
                        if isinstance(error, asyncio.CancelledError):
                            completion.set_result(False)
                        else:
                            # A server error could include request content.
                            completion.set_exception(RuntimeError("Photo send failed."))
                    if request.get("image_url") is not None and not isinstance(error, asyncio.CancelledError):
                        raise RuntimeError("Photo request failed.") from None
                    raise

            elif request.get("type") == "local_speech":
                await self._send_local_speech_request(
                    connection=connection,
                    text=request.get(
                        "text",
                        "",
                    ),
                )

    async def _send_text_request(self, connection, text, image_url=None, respond=True):
        if self._stop_event.is_set() or self._retired.is_set():
            return
        message = str(text).strip()
        if not message:
            return
        if image_url is not None:
            self._validate_image_url(image_url)
            if getattr(self, "_focus_photo_questions", False):
                message = (
                    "Use the image attached to this message as the visual evidence. "
                    "Analyze the actual picture; do not search for or display other pictures. "
                    "If the user has not asked a question yet, wait for their spoken question. "
                    "User message: " + message
                )
        content = [{"type": "input_text", "text": message}]
        if image_url is not None:
            content.append({"type": "input_image", "image_url": image_url, "detail": "auto"})

        self._web_search_used_this_turn = False
        self._web_search_last_output = None
        if respond:
            self._emit_status("Realtime answering...")
        await connection.conversation.item.create(item={
            "type": "message", "role": "user", "content": content,
        })
        # A typed image question or the first spoken question after an
        # explicit Ask by Voice must answer from the image itself.
        self._photo_response_pending = bool(
            image_url is not None and getattr(self, "_focus_photo_questions", False)
        )
        if respond and not self._stop_event.is_set():
            await self._create_response_once(connection)

    async def _send_local_speech_request(
        self,
        connection,
        text,
    ):
        """
        Ask the current Realtime voice to read local result text exactly.

        conversation='none' keeps this vocalization outside the normal
        conversational history. The local result itself is already stored
        and displayed by AIScreen.
        """
        message = str(text or "").strip()

        if not message:
            return

        instructions = (
            "Read the following M12 local result aloud exactly as written. "
            "Do not answer it, explain it, summarize it, translate it, or add "
            "any words before or after it. Preserve the language and numbers.\n\n"
            "M12 LOCAL RESULT:\n"
            + message
        )

        self._local_speech_response = True
        self._response_in_progress = True
        self._response_transcript = ""

        # Enter LOCAL protected state before requesting audio. This closes the
        # small gap where the microphone could otherwise remain live until the
        # first speaker chunk arrived.
        self.pause_microphone_for_local_answer()

        try:
            await connection.send(
                {
                    "type": "response.create",
                    "response": {
                        "conversation": "none",
                        "output_modalities": [
                            "audio",
                        ],
                        "instructions": instructions,
                        "input": [
                            {
                                "type": "message",
                                "role": "user",
                                "content": [
                                    {
                                        "type": "input_text",
                                        "text": message,
                                    }
                                ],
                            }
                        ],
                    },
                }
            )
        except Exception:
            self._local_speech_response = False
            self._response_in_progress = False
            raise

    async def _create_response_once(
        self,
        connection,
    ):
        """Start at most one assistant response for the current turn."""
        if self._stop_event.is_set() or self._retired.is_set():
            return False

        if self._response_in_progress:
            print(
                "[Realtime] Response already in progress; "
                "duplicate response request ignored."
            )
            return False

        self._response_in_progress = True

        try:
            if getattr(self, "_photo_response_pending", False):
                # Scope the restriction to this one response. Normal timer,
                # image search and other skills remain available afterwards.
                await connection.response.create(response={"tool_choice": "none"})
                self._photo_response_pending = False
            else:
                await connection.response.create()
            return True
        except Exception:
            self._response_in_progress = False
            raise

    def _is_duplicate_transcript(
        self,
        event,
        transcript,
    ):
        """Return True when a completed transcript event was already handled."""
        item_id = str(
            getattr(
                event,
                "item_id",
                "",
            )
        ).strip()

        if item_id:
            if item_id in self._processed_transcript_ids:
                return True

            self._processed_transcript_ids.add(item_id)

            # Prevent an unbounded set during very long sessions.
            if len(self._processed_transcript_ids) > 500:
                self._processed_transcript_ids.clear()
                self._processed_transcript_ids.add(item_id)

            return False

        normalized = " ".join(
            str(transcript).strip().lower().split()
        )
        now = time.monotonic()

        duplicate = (
            normalized
            and normalized == self._last_transcript_text
            and now - self._last_transcript_time < 2.0
        )

        self._last_transcript_text = normalized
        self._last_transcript_time = now
        return duplicate

    async def _send_microphone_audio(
        self,
        connection,
    ):
        """
        Transfer microphone callback data to the WebSocket.
        """
        while not self._stop_event.is_set():
            if (
                not self._conversation_active.is_set()
                or not self._microphone_enabled.is_set()
            ):
                await asyncio.sleep(0.02)
                continue

            try:
                audio_bytes = (
                    self._microphone_queue.get_nowait()
                )
            except queue.Empty:
                await asyncio.sleep(0.005)
                continue

            encoded = base64.b64encode(
                audio_bytes
            ).decode("ascii")

            await connection.input_audio_buffer.append(
                audio=encoded
            )

    async def _receive_events(
        self,
        connection,
    ):
        async for event in connection:
            if self._stop_event.is_set():
                break

            event_type = str(
                getattr(
                    event,
                    "type",
                    "",
                )
            )

            if event_type == (
                "input_audio_buffer.speech_started"
            ):
                # A new user turn can interrupt an AI response only when
                # Echo Protection is OFF. With protection ON the microphone
                # is paused, so this branch will normally not fire.
                echo_protection_on = (
                    self._refresh_echo_protection_setting()
                )

                if (
                    not echo_protection_on
                    and not self._local_speech_response
                ):
                    # Stop Python-side queued speaker PCM immediately.
                    self._drain_queue(
                        self._speaker_queue
                    )

                    with self._speaker_timing_lock:
                        self._speaker_playback_until = 0.0

                    # Stop Android-native queued PCM too, otherwise already
                    # buffered audio keeps playing even after response.cancel.
                    if IS_ANDROID:
                        try:
                            self._flush_android_speaker_audio()

                        except Exception as error:
                            print(
                                "[Realtime] Barge-in speaker clear error: "
                                f"{type(error).__name__}: {error}"
                            )

                    # Cancel the server-side response so no more audio deltas
                    # are generated for the interrupted answer.
                    try:
                        await connection.send(
                            {
                                "type": "response.cancel",
                            }
                        )
                    except Exception:
                        # If no response is active, cancellation is harmless.
                        pass

                self._response_in_progress = False
                self._response_transcript = ""
                self._assistant_speaking.clear()

                # The user is now the active speaker. Re-apply policy so
                # full-duplex AI mode remains listening after cancellation.
                self._apply_microphone_policy()
                self._emit_speech_started()

            elif event_type == (
                "input_audio_buffer.speech_stopped"
            ):
                self._emit_speech_stopped()

            elif event_type == (
                "conversation.item.input_audio_transcription.delta"
            ):
                delta = str(
                    getattr(
                        event,
                        "delta",
                        "",
                    )
                )

                if delta:
                    self._user_transcript += delta

            elif event_type == (
                "conversation.item.input_audio_transcription.completed"
            ):
                buffered_transcript = (
                    self._user_transcript.strip()
                )

                transcript = str(
                    getattr(
                        event,
                        "transcript",
                        "",
                    )
                ).strip()

                if not transcript:
                    transcript = buffered_transcript

                self._user_transcript = ""

                if not transcript:
                    print(
                        "[Realtime] Empty completed transcription."
                    )
                    if (
                        not self._assistant_speaking.is_set()
                        and not self._local_speech_response
                    ):
                        self._emit_status(
                            "Realtime voice is listening."
                        )
                    continue

                if AIActions.is_stop_voice_command(transcript):
                    # Ignore a possible assistant echo unless room capture is active.
                    if self._microphone_enabled.is_set():
                        self._stop_event.set()
                        self._conversation_active.clear()
                        self._microphone_enabled.clear()
                        self._emit_user_transcript(transcript)
                        break
                    continue

                echo_protection_on = (
                    self._refresh_echo_protection_setting()
                )

                suppress_for_assistant = (
                    echo_protection_on
                    and self._assistant_speaking.is_set()
                )

                suppress_for_local = (
                    self._local_speech_response
                    or time.monotonic()
                    < self._local_echo_suppress_until
                )

                if (
                    suppress_for_assistant
                    or suppress_for_local
                ):
                    print(
                        "[Realtime] Ignored speaker echo transcript: "
                        + transcript
                    )
                    continue

                if self._is_duplicate_transcript(
                    event,
                    transcript,
                ):
                    print(
                        "[Realtime] Duplicate completed "
                        "transcript ignored."
                    )
                    continue

                self._web_search_used_this_turn = False
                self._web_search_last_output = None

                self._emit_user_transcript(
                    transcript
                )

                # One narrow local exception: never turn an explicit request
                # to redisplay the user's uploaded photograph into a web search.
                if self._handle_uploaded_photo_transcript(transcript):
                    continue

                # Other natural-language requests are resolved by Realtime tools.
                self._emit_status(
                    "Realtime answering..."
                )
                await self._create_response_once(
                    connection
                )

            elif event_type == (
                "response.function_call_arguments.done"
            ):
                await self._handle_function_call(
                    connection=connection,
                    event=event,
                )

            elif event_type == (
                "response.output_audio.delta"
            ):
                delta = str(
                    getattr(
                        event,
                        "delta",
                        "",
                    )
                )

                if delta:
                    audio_bytes = (
                        base64.b64decode(
                            delta
                        )
                    )

                    # Any output audio means the assistant is physically
                    # speaking. The common microphone policy decides whether
                    # this must mute input or remain full-duplex for barge-in.
                    first_audio_chunk = (
                        not self._assistant_speaking.is_set()
                    )
                    self._assistant_speaking.set()

                    mic_enabled = self._apply_microphone_policy()

                    if (
                        first_audio_chunk
                        and not mic_enabled
                        and not self._local_speech_response
                    ):
                        self._emit_status(
                            "Ace speaking — microphone paused."
                        )

                    self._queue_speaker_audio(
                        audio_bytes
                    )

            elif event_type == (
                "response.output_audio.done"
            ):
                # Server finished generating audio. Keep speaking state until
                # the local/native speaker queues are physically drained.
                self._schedule_microphone_resume_after_speaker()

            elif event_type == (
                "response.output_audio_transcript.delta"
            ):
                delta = str(
                    getattr(
                        event,
                        "delta",
                        "",
                    )
                )

                if delta:
                    self._response_transcript += delta

                    if not self._local_speech_response:
                        self._emit_text_delta(
                            delta
                        )

            elif event_type == (
                "response.output_audio_transcript.done"
            ):
                transcript = str(
                    getattr(
                        event,
                        "transcript",
                        self._response_transcript,
                    )
                ).strip()

                if not transcript:
                    transcript = (
                        self._response_transcript.strip()
                    )

                self._response_transcript = ""

                if (
                    transcript
                    and not self._local_speech_response
                ):
                    self._emit_text_done(
                        transcript
                    )

            elif event_type == (
                "response.done"
            ):
                self._response_in_progress = False

                with self._music_recognition_lock:
                    music_request_active = (
                        self._music_recognition_request_active
                    )
                    music_waiting_for_ack = (
                        self._music_recognition_waiting_for_ack
                    )

                if (
                    music_request_active
                    and not music_waiting_for_ack
                    and not self._music_recognition_capture_started.is_set()
                ):
                    # The response that selected recognize_music is complete.
                    # A separate local acknowledgement can now be spoken.
                    self._music_recognition_response_done.set()

                if self._assistant_speaking.is_set():
                    self._schedule_microphone_resume_after_speaker()
                else:
                    was_local = self._local_speech_response
                    self._local_speech_response = False
                    self._apply_microphone_policy(
                        emit_status=True,
                    )

                    if was_local:
                        self._emit_local_speech_done()

                if self._pending_tool_followup:
                    self._pending_tool_followup = False
                    self._emit_status(
                        "Realtime answering..."
                    )
                    await self._create_response_once(
                        connection
                    )
                elif not music_request_active:
                    self._emit_status(
                        "Realtime ready."
                    )

            elif event_type == "error":
                self._response_in_progress = False
                error_object = getattr(
                    event,
                    "error",
                    None,
                )

                message = str(
                    getattr(
                        error_object,
                        "message",
                        "Unknown Realtime error",
                    )
                )

                code = str(
                    getattr(
                        error_object,
                        "code",
                        "",
                    )
                )

                if code:
                    message = (
                        f"{code}: {message}"
                    )

                message = self._redact_image_error(message)
                self._last_error = message
                self._emit_error(
                    message
                )

    async def _handle_function_call(
        self,
        connection,
        event,
    ):
        """Execute a Realtime function call and return its result."""
        name = str(getattr(event, "name", "")).strip()
        call_id = str(getattr(event, "call_id", "")).strip()
        raw_arguments = getattr(event, "arguments", "{}")

        if not call_id:
            print(
                "[Realtime] Function call ignored because call_id is missing."
            )
            return

        if name == "show_images":
            output = self._execute_show_images_tool(
                raw_arguments
            )
        elif name == "show_uploaded_photo":
            output = self._execute_show_uploaded_photo_tool()
        elif name == "web_search":
            if (
                self._web_search_used_this_turn
                and self._web_search_last_output is not None
            ):
                print(
                    "[Realtime] Additional web_search suppressed; "
                    "reusing first result for this user turn."
                )
                output = dict(
                    self._web_search_last_output
                )
                output["reused"] = True
            else:
                output = await self._execute_web_search_tool(
                    raw_arguments
                )
                self._web_search_used_this_turn = True
                self._web_search_last_output = dict(
                    output
                )
        elif name == "recognize_music":
            started = self._start_music_recognition_tool(
                connection=connection,
                call_id=call_id,
                raw_arguments=raw_arguments,
            )

            if started:
                # This tool call is completed later, after Ace's acknowledgement,
                # the exact 7-second sample, and the AudD result.
                return

            output = {
                "ok": False,
                "error": "Music recognition is already running.",
            }
        elif name == "get_current_time":
            output = self._execute_get_current_time_tool()
        elif name == "control_timer":
            output = self._execute_control_timer_tool(
                raw_arguments
            )
        else:
            output = {
                "ok": False,
                "error": "Unsupported M12 tool.",
            }

        await connection.conversation.item.create(
            item={
                "type": "function_call_output",
                "call_id": call_id,
                "output": json.dumps(
                    output,
                    ensure_ascii=False,
                ),
            }
        )

        self._pending_tool_followup = True

    @staticmethod
    def _clean_web_search_answer(
        answer,
    ):
        """Prepare a concise web answer for natural voice playback."""
        value = str(answer or "").strip()

        if not value:
            return ""

        value = value.replace("**", "")
        value = value.replace("__", "")
        value = value.replace("`", "")

        cleaned_lines = []

        for raw_line in value.splitlines():
            line = raw_line.strip()

            if not line:
                continue

            if line.startswith(("- ", "* ", "• ")):
                line = line[2:].strip()

            if line.startswith("#"):
                line = line.lstrip("#").strip()

            if line:
                cleaned_lines.append(line)

        return " ".join(cleaned_lines).strip()

    async def _execute_web_search_tool(
        self,
        raw_arguments,
    ):
        """Search the live web through the OpenAI Responses API."""
        try:
            arguments = json.loads(
                raw_arguments or "{}"
            )
        except Exception as error:
            return {
                "ok": False,
                "error": (
                    "Invalid web search arguments: "
                    f"{type(error).__name__}: {error}"
                ),
            }

        query = str(
            arguments.get("query", "")
        ).strip()

        if not query:
            return {
                "ok": False,
                "error": "Web search query is empty.",
            }

        cache_key = " ".join(
            query.lower().split()
        )
        now = time.monotonic()

        cached = self._web_search_cache.get(
            cache_key
        )

        if cached is not None:
            cached_at, cached_answer = cached

            if (
                now - cached_at
                <= self._web_search_cache_ttl
            ):
                print(
                    "[Realtime] web_search cache hit: "
                    f"{query}"
                )
                return {
                    "ok": True,
                    "query": query,
                    "answer": cached_answer,
                    "cached": True,
                }

            self._web_search_cache.pop(
                cache_key,
                None,
            )

        print(
            f"[Realtime] web_search requested: {query}"
        )

        # Use the same status-callback path as Music Recognition. The AI
        # screen already owns the visual activity treatment, so keep this
        # service to one stable status message instead of creating a second
        # animation system here.
        self._emit_status(
            "Searching the web..."
        )

        prompt = (
            "Search the live web for the question below. "
            "Return only the answer M12 should speak aloud. "
            "Use 2 to 4 short sentences unless the user clearly "
            "asks for more detail. No markdown, no headings, no "
            "preamble, and do not repeat the question. Prefer the "
            "newest reliable information when freshness matters. "
            "Do not include raw URLs in the spoken answer.\n\n"
            f"Question: {query}"
        )

        try:
            response = await asyncio.wait_for(
                self.client.responses.create(
                    model="gpt-5.6-luna",
                    tools=[
                        {
                            "type": "web_search",
                        },
                    ],
                    input=prompt,
                    reasoning={
                        "effort": "low",
                    },
                    max_output_tokens=600,
                ),
                timeout=25.0,
            )

            answer = self._clean_web_search_answer(
                response.output_text
            )

            print(
                "[Realtime] web_search answer: "
                + repr(answer)
            )

            if not answer:
                return {
                    "ok": False,
                    "error": (
                        "No reliable web results were found. Tell the user clearly that no results were found."
                    ),
                }

            self._web_search_cache[
                cache_key
            ] = (
                time.monotonic(),
                answer,
            )

            if len(self._web_search_cache) > 20:
                oldest_key = min(
                    self._web_search_cache,
                    key=lambda key: (
                        self._web_search_cache[
                            key
                        ][0]
                    ),
                )
                self._web_search_cache.pop(
                    oldest_key,
                    None,
                )

            return {
                "ok": True,
                "query": query,
                "answer": answer,
                "cached": False,
            }

        except asyncio.TimeoutError:
            print(
                "[Realtime] web_search timed out "
                "after 25 seconds."
            )
            return {
                "ok": False,
                "error": (
                    "The web search did not return results before the timeout. Tell the user clearly that the search did not return results in time."
                ),
            }

        except Exception as error:
            print(
                "[Realtime] web_search error: "
                f"{type(error).__name__}: {error}"
            )

            return {
                "ok": False,
                "error": (
                    "Web search failed: "
                    f"{type(error).__name__}: {error}"
                ),
            }

    def _execute_get_current_time_tool(
        self,
    ):
        """Get current device time through M12 TimeSkill."""
        command = "__M12_TIME__"

        print(
            "[Realtime] get_current_time requested"
        )

        handled, answer = self._route_local_request(
            command
        )

        if not handled:
            return {
                "ok": False,
                "error": "M12 TimeSkill did not accept the time request.",
            }

        return {
            "ok": True,
            "local_time": answer,
        }

    def _execute_control_timer_tool(
        self,
        raw_arguments,
    ):
        """Execute a structured Realtime timer command through M12 TimerSkill."""
        try:
            if isinstance(raw_arguments, str):
                arguments = json.loads(raw_arguments or "{}")
            elif isinstance(raw_arguments, dict):
                arguments = raw_arguments
            else:
                arguments = {}
        except json.JSONDecodeError as error:
            print(
                "[Realtime] control_timer arguments error: "
                f"{type(error).__name__}: {error}"
            )
            return {
                "ok": False,
                "error": "Invalid control_timer arguments.",
            }

        action = str(
            arguments.get("action", "")
        ).strip().lower()

        if action not in {"start", "pause", "resume", "stop", "reset", "status"}:
            return {
                "ok": False,
                "error": "Unsupported timer action.",
                "action": action,
            }

        seconds = 0

        if action == "start":
            try:
                seconds = int(
                    arguments.get("seconds", 0)
                )
            except (TypeError, ValueError):
                seconds = 0

            if seconds <= 0 or seconds > 86399:
                return {
                    "ok": False,
                    "error": (
                        "Timer duration must be between "
                        "1 and 86399 seconds."
                    ),
                    "seconds": seconds,
                }

        payload = {"action": action}

        if action == "start":
            payload["seconds"] = seconds

        # Send a language-independent internal command to TimerSkill.
        command = (
            "__M12_TIMER__:"
            + json.dumps(
                payload,
                ensure_ascii=False,
            )
        )

        print(
            f"[Realtime] control_timer action={action}"
            + (
                f" seconds={seconds}"
                if action == "start"
                else ""
            )
        )

        handled, answer = self._route_local_request(
            command
        )

        if not handled:
            return {
                "ok": False,
                "error": "M12 TimerSkill did not accept the timer request.",
                "action": action,
                "seconds": seconds,
            }

        # TimerSkill intentionally returns no local speech for structured
        # commands. Realtime gives one confirmation in the selected language.
        result = {
            "ok": True,
            "action": action,
        }

        if action == "start":
            result["seconds"] = seconds
        if action == "status":
            result["remaining_time"] = answer
            result["instruction"] = (
                "Tell the user the remaining time exactly as returned in "
                "remaining_time. Do not invent a duration."
            )

        return result

    def _start_music_recognition_tool(
        self,
        connection,
        call_id,
        raw_arguments,
    ):
        """Start one non-blocking Music Recognition workflow."""
        del raw_arguments

        with self._music_recognition_lock:
            if self._music_recognition_request_active:
                return False

            self._music_recognition_request_active = True
            self._music_recognition_waiting_for_ack = False
            self._music_recognition_capture_active = False
            self._music_recognition_audio.clear()

        self._music_recognition_response_done.clear()
        self._music_recognition_capture_started.clear()
        self._music_recognition_capture_done.clear()

        print(
            "[Realtime] recognize_music requested"
        )

        worker = threading.Thread(
            target=self._music_recognition_worker_main,
            args=(
                connection,
                call_id,
            ),
            name="M12MusicRecognition",
            daemon=True,
        )
        self._music_recognition_worker = worker
        worker.start()
        return True

    def _music_recognition_worker_main(
        self,
        connection,
        call_id,
    ):
        """
        Run Music Recognition without blocking the Realtime receive loop.

        Ace first speaks a short acknowledgement. When the speaker is
        physically drained, the existing microphone records exactly 7 seconds
        of consecutive 24 kHz mono PCM. Only then is the WAV sent to AudD.
        """
        output = None

        try:
            if not self._music_recognition_response_done.wait(
                timeout=10.0
            ):
                raise RuntimeError(
                    "Timed out waiting for the music tool response to finish."
                )

            if self._stop_event.is_set():
                raise RuntimeError(
                    "Realtime voice stopped before music recognition started."
                )

            with self._music_recognition_lock:
                self._music_recognition_waiting_for_ack = True

            if not self.speak_local_answer(
                "Let me listen to the music."
            ):
                raise RuntimeError(
                    "M12 could not speak the music-listening acknowledgement."
                )

            if not self._music_recognition_capture_started.wait(
                timeout=30.0
            ):
                raise RuntimeError(
                    "Timed out waiting for the microphone sample to start."
                )

            if not self._music_recognition_capture_done.wait(
                timeout=12.0
            ):
                raise RuntimeError(
                    "Timed out while recording the 7-second music sample."
                )

            if self._stop_event.is_set():
                raise RuntimeError("Voice stopped.")
            with self._music_recognition_lock:
                audio_bytes = bytes(
                    self._music_recognition_audio[
                        :self._music_recognition_target_bytes
                    ]
                )
                self._music_recognition_capture_active = False

            # The sample is complete. In Voice mode normal Realtime listening
            # resumes. In keyboard-only mode the microphone is shut back off
            # immediately while AudD processes the saved WAV.
            self._apply_microphone_policy(
                emit_status=False,
            )
            self._emit_status(
                "Realtime text is ready."
                if self._text_input_mode
                else "Realtime voice is listening."
            )

            if len(audio_bytes) != self._music_recognition_target_bytes:
                raise RuntimeError(
                    "Music sample size is "
                    f"{len(audio_bytes)} bytes; expected "
                    f"{self._music_recognition_target_bytes}."
                )

            audio_path = (
                MusicRecognitionService.DEFAULT_AUDIO_PATH
            )
            audio_path.parent.mkdir(
                parents=True,
                exist_ok=True,
            )

            with wave.open(
                str(audio_path),
                "wb",
            ) as audio_file:
                audio_file.setnchannels(CHANNELS)
                audio_file.setsampwidth(SAMPLE_WIDTH)
                audio_file.setframerate(SAMPLE_RATE)
                audio_file.writeframes(audio_bytes)

            print(
                "[Realtime] Music recognition audio saved: "
                f"{len(audio_bytes)} bytes"
            )

            handled, answer = self._route_local_request(
                "__M12_RECOGNIZE_MUSIC__"
            )

            if not handled:
                output = {
                    "ok": False,
                    "error": (
                        "M12 music recognition did not accept the request."
                    ),
                }
            else:
                output = {
                    "ok": True,
                    "answer": str(answer or "").strip(),
                }

        except Exception as error:
            print(
                "[Realtime] Music recognition error: "
                f"{type(error).__name__}: {error}"
            )
            output = {
                "ok": False,
                "error": str(error),
            }

        finally:
            with self._music_recognition_lock:
                self._music_recognition_capture_active = False
                self._music_recognition_waiting_for_ack = False
                self._music_recognition_request_active = False

            if (
                self.is_conversation_active
                and self._microphone_enabled.is_set()
            ):
                self._emit_status(
                    "Realtime voice is listening."
                )

        self._complete_music_recognition_tool(
            connection=connection,
            call_id=call_id,
            output=output,
        )

    def _complete_music_recognition_tool(
        self,
        connection,
        call_id,
        output,
    ):
        """Return the completed Music Recognition result to Realtime."""
        loop = self._loop

        if (
            loop is None
            or not loop.is_running()
            or self._stop_event.is_set()
        ):
            return

        future = asyncio.run_coroutine_threadsafe(
            self._send_music_recognition_tool_result(
                connection=connection,
                call_id=call_id,
                output=output,
            ),
            loop,
        )

        def _report_completion_error(done_future):
            try:
                done_future.result()
            except Exception as error:
                print(
                    "[Realtime] Music recognition completion error: "
                    f"{type(error).__name__}: {error}"
                )

        future.add_done_callback(
            _report_completion_error
        )

    async def _send_music_recognition_tool_result(
        self,
        connection,
        call_id,
        output,
    ):
        """Send Music Recognition output and request the final spoken answer."""
        await connection.conversation.item.create(
            item={
                "type": "function_call_output",
                "call_id": call_id,
                "output": json.dumps(
                    output,
                    ensure_ascii=False,
                ),
            }
        )

        self._emit_status(
            "Realtime answering..."
        )
        await self._create_response_once(
            connection
        )

    def _handle_uploaded_photo_transcript(self, transcript):
        from services.conversation_photos import is_local_photo_request
        if not is_local_photo_request(transcript):
            return False
        handled, answer = self._route_local_request(transcript)
        if handled and answer:
            self._emit_local_answer(answer)
        elif not handled and not self._stop_event.is_set():
            self._emit_local_answer(
                "Не удалось показать загруженную фотографию." if self.language == "ru"
                else "Unable to display the uploaded photograph.")
        # Even if local rendering failed, never send this turn to image search.
        return True

    def _execute_show_uploaded_photo_tool(self):
        from services.conversation_photos import LOCAL_PHOTO_TOOL
        handled, answer = self._route_local_request(LOCAL_PHOTO_TOOL)
        if not handled:
            return {"ok": False, "message": "Local photo display is unavailable."}
        # The model receives only the display status, never the attachment bytes.
        return {"ok": bool(answer), "message": answer or "Photo display cancelled."}

    def _execute_show_images_tool(
        self,
        raw_arguments,
    ):
        """Execute the model-selected image request through M12 ImageSkill."""
        try:
            if isinstance(raw_arguments, str):
                arguments = json.loads(raw_arguments or "{}")
            elif isinstance(raw_arguments, dict):
                arguments = raw_arguments
            else:
                arguments = {}
        except json.JSONDecodeError as error:
            print(
                "[Realtime] show_images arguments error: "
                f"{type(error).__name__}: {error}"
            )
            return {
                "ok": False,
                "error": "Invalid show_images arguments.",
            }

        raw_subjects = arguments.get("subjects", [])
        if isinstance(raw_subjects, str):
            raw_subjects = [raw_subjects]

        subjects = []
        if isinstance(raw_subjects, (list, tuple)):
            for subject in raw_subjects:
                clean = " ".join(str(subject).strip().split())
                if clean and clean not in subjects:
                    subjects.append(clean)
                if len(subjects) >= 8:
                    break

        if not subjects:
            return {
                "ok": False,
                "error": "No image subjects were supplied.",
            }

        from services.conversation_photos import is_local_photo_request
        if len(subjects) == 1 and is_local_photo_request("show " + subjects[0]):
            return self._execute_show_uploaded_photo_tool()
        command = (
            "__M12_IMAGE_SUBJECTS__:"
            + json.dumps(subjects, ensure_ascii=False)
        )

        print(
            "[Realtime] show_images subjects: "
            + repr(subjects)
        )

        handled, answer = self._route_local_request(
            command
        )

        if not handled:
            return {
                "ok": False,
                "error": "M12 image display did not accept the request.",
                "subjects": subjects,
            }

        if answer:
            self._emit_local_answer(answer)

        return {
            "ok": True,
            "subjects": subjects,
        }

    # -------------------------------------------------------------
    # Android SDL2 audio backend
    # -------------------------------------------------------------
    def _load_android_sdl(
        self,
    ):
        if not IS_ANDROID:
            raise RuntimeError(
                "Android SDL2 audio requested on a non-Android platform."
            )

        if self._android_sdl is not None:
            return self._android_sdl

        candidates = []

        found = ctypes.util.find_library("SDL2")
        if found:
            candidates.append(found)

        candidates.extend(
            [
                "libSDL2.so",
                "SDL2",
            ]
        )

        last_error = None
        sdl = None

        for name in candidates:
            try:
                sdl = ctypes.CDLL(name)
                break
            except Exception as error:
                last_error = error

        if sdl is None:
            raise RuntimeError(
                "SDL2 audio library could not be loaded on Android. "
                f"Last error: {last_error}"
            )

        sdl.SDL_InitSubSystem.argtypes = [ctypes.c_uint32]
        sdl.SDL_InitSubSystem.restype = ctypes.c_int

        sdl.SDL_GetError.argtypes = []
        sdl.SDL_GetError.restype = ctypes.c_char_p

        sdl.SDL_OpenAudioDevice.argtypes = [
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.POINTER(SDL_AudioSpec),
            ctypes.POINTER(SDL_AudioSpec),
            ctypes.c_int,
        ]
        sdl.SDL_OpenAudioDevice.restype = ctypes.c_uint32

        sdl.SDL_PauseAudioDevice.argtypes = [
            ctypes.c_uint32,
            ctypes.c_int,
        ]
        sdl.SDL_PauseAudioDevice.restype = None

        sdl.SDL_CloseAudioDevice.argtypes = [ctypes.c_uint32]
        sdl.SDL_CloseAudioDevice.restype = None

        sdl.SDL_ClearQueuedAudio.argtypes = [ctypes.c_uint32]
        sdl.SDL_ClearQueuedAudio.restype = None

        sdl.SDL_GetQueuedAudioSize.argtypes = [ctypes.c_uint32]
        sdl.SDL_GetQueuedAudioSize.restype = ctypes.c_uint32

        sdl.SDL_DequeueAudio.argtypes = [
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        sdl.SDL_DequeueAudio.restype = ctypes.c_uint32

        sdl.SDL_QueueAudio.argtypes = [
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        sdl.SDL_QueueAudio.restype = ctypes.c_int

        result = sdl.SDL_InitSubSystem(SDL_INIT_AUDIO)

        if result != 0:
            raise RuntimeError(
                "SDL2 Android audio initialization failed: "
                + self._android_sdl_error(sdl)
            )

        self._android_sdl = sdl
        return sdl

    @staticmethod
    def _android_sdl_error(
        sdl,
    ):
        try:
            value = sdl.SDL_GetError()
            if value:
                return value.decode(
                    "utf-8",
                    errors="replace",
                )
        except Exception:
            pass

        return "Unknown SDL2 audio error"

    def _check_android_microphone_permission(
        self,
    ):
        try:
            from android.permissions import (
                Permission,
                check_permission,
            )

            if check_permission(Permission.RECORD_AUDIO):
                return True

        except Exception as error:
            raise RuntimeError(
                "Unable to check Android microphone permission: "
                f"{type(error).__name__}: {error}"
            ) from error

        raise RuntimeError(
            "Android microphone permission is not granted. "
            "Allow Microphone permission for M12 OS."
        )

    def _open_android_audio_device(
        self,
        *,
        capture,
    ):
        sdl = self._load_android_sdl()

        desired = SDL_AudioSpec()
        desired.freq = SAMPLE_RATE
        desired.format = AUDIO_S16LSB
        desired.channels = CHANNELS
        desired.samples = INPUT_FRAMES
        desired.callback = None
        desired.userdata = None

        obtained = SDL_AudioSpec()

        device_id = sdl.SDL_OpenAudioDevice(
            None,
            1 if capture else 0,
            ctypes.byref(desired),
            ctypes.byref(obtained),
            0,
        )

        if device_id == 0:
            kind = "microphone" if capture else "speaker"
            raise RuntimeError(
                f"Unable to open Android {kind} at "
                f"{SAMPLE_RATE} Hz: "
                + self._android_sdl_error(sdl)
            )

        if (
            int(obtained.format) != AUDIO_S16LSB
            or int(obtained.channels) != CHANNELS
            or int(obtained.freq) != SAMPLE_RATE
        ):
            try:
                sdl.SDL_CloseAudioDevice(device_id)
            except Exception:
                pass

            raise RuntimeError(
                "Android audio device did not accept "
                "24 kHz mono signed 16-bit PCM. "
                f"Obtained: {int(obtained.freq)} Hz, "
                f"{int(obtained.channels)} channel(s), "
                f"format=0x{int(obtained.format):04x}"
            )

        return sdl, int(device_id)

    def _android_microphone_worker(
        self,
    ):
        """
        Android microphone capture using the platform AudioRecord API.

        Important:
            Android microphone capture uses AudioRecord and Android speaker
            playback uses AudioTrack. Keeping both paths on Android native
            audio avoids tying continuous Voice to the paused SDL activity.
        """
        if self._stop_event.is_set() or self._retired.is_set():
            return

        recorder = None
        recording_started = False
        acoustic_echo_canceler = None

        try:
            self._check_android_microphone_permission()

            from jnius import autoclass

            AudioRecord = autoclass(
                "android.media.AudioRecord"
            )
            AudioFormat = autoclass(
                "android.media.AudioFormat"
            )
            AudioSource = autoclass(
                "android.media.MediaRecorder$AudioSource"
            )

            try:
                AcousticEchoCanceler = autoclass(
                    "android.media.audiofx.AcousticEchoCanceler"
                )
            except Exception:
                AcousticEchoCanceler = None

            channel_config = int(
                AudioFormat.CHANNEL_IN_MONO
            )
            audio_format = int(
                AudioFormat.ENCODING_PCM_16BIT
            )

            # Prefer the native 24 kHz rate expected by OpenAI Realtime.
            # Most modern Android devices support it. If the device reports
            # that 24 kHz is unavailable, fall back to 48 kHz and downsample
            # by 2 before placing PCM into the Realtime queue.
            capture_rate = SAMPLE_RATE
            min_buffer = int(
                AudioRecord.getMinBufferSize(
                    capture_rate,
                    channel_config,
                    audio_format,
                )
            )

            if min_buffer <= 0:
                capture_rate = SAMPLE_RATE * 2
                min_buffer = int(
                    AudioRecord.getMinBufferSize(
                        capture_rate,
                        channel_config,
                        audio_format,
                    )
                )

            if min_buffer <= 0:
                raise RuntimeError(
                    "Android AudioRecord does not support "
                    "24 kHz or 48 kHz mono PCM16 input."
                )

            output_frames = INPUT_FRAMES
            capture_frames = (
                output_frames
                if capture_rate == SAMPLE_RATE
                else output_frames * 2
            )

            read_bytes = (
                capture_frames
                * CHANNELS
                * SAMPLE_WIDTH
            )

            recorder_buffer_bytes = max(
                min_buffer * 2,
                read_bytes * 4,
            )

            source_candidates = []

            # VOICE_COMMUNICATION is the correct Android source for
            # full-duplex assistant/conversation audio. On supported devices
            # it enables the platform's communication processing path,
            # including hardware/software echo cancellation where available.
            try:
                source_candidates.append(
                    int(AudioSource.VOICE_COMMUNICATION)
                )
            except Exception:
                pass

            try:
                source_candidates.append(
                    int(AudioSource.VOICE_RECOGNITION)
                )
            except Exception:
                pass

            source_candidates.append(
                int(AudioSource.MIC)
            )

            # Preserve order while removing duplicate integer constants.
            source_candidates = list(
                dict.fromkeys(source_candidates)
            )

            last_error = None

            for source in source_candidates:
                candidate = None

                try:
                    candidate = AudioRecord(
                        source,
                        capture_rate,
                        channel_config,
                        audio_format,
                        recorder_buffer_bytes,
                    )

                    if int(candidate.getState()) != int(
                        AudioRecord.STATE_INITIALIZED
                    ):
                        try:
                            candidate.release()
                        except Exception:
                            pass
                        candidate = None
                        continue

                    recorder = candidate
                    break

                except Exception as error:
                    last_error = error

                    if candidate is not None:
                        try:
                            candidate.release()
                        except Exception:
                            pass

            if recorder is None:
                raise RuntimeError(
                    "Unable to initialize Android AudioRecord"
                    + (
                        f": {type(last_error).__name__}: {last_error}"
                        if last_error is not None
                        else "."
                    )
                )

            # Store only for diagnostics. The worker owns start/stop/release.
            self._android_audio_record = recorder

            # Explicitly enable Android AcousticEchoCanceler when the device
            # exposes it for this AudioRecord session. This is what allows
            # Echo Protection OFF to remain full-duplex without the assistant's
            # own speaker overwhelming the user's interruption.
            if AcousticEchoCanceler is not None:
                try:
                    if bool(
                        AcousticEchoCanceler.isAvailable()
                    ):
                        acoustic_echo_canceler = (
                            AcousticEchoCanceler.create(
                                int(
                                    recorder.getAudioSessionId()
                                )
                            )
                        )

                        if acoustic_echo_canceler is not None:
                            acoustic_echo_canceler.setEnabled(
                                True
                            )
                            print(
                                "[Realtime] Android AcousticEchoCanceler enabled."
                            )
                except Exception as error:
                    acoustic_echo_canceler = None
                    print(
                        "[Realtime] Android AcousticEchoCanceler unavailable: "
                        f"{type(error).__name__}: {error}"
                    )

            recorder.startRecording()
            recording_started = True

            if int(recorder.getRecordingState()) != int(
                AudioRecord.RECORDSTATE_RECORDING
            ):
                raise RuntimeError(
                    "Android AudioRecord did not enter recording state."
                )

            audio_buffer = bytearray(
                read_bytes
            )

            while (
                not self._stop_event.is_set()
                and self._conversation_active.is_set()
            ):
                received = int(
                    recorder.read(
                        audio_buffer,
                        0,
                        read_bytes,
                    )
                )

                if received <= 0:
                    if received == int(
                        AudioRecord.ERROR_DEAD_OBJECT
                    ):
                        raise RuntimeError(
                            "Android AudioRecord device became unavailable."
                        )

                    if received in {
                        int(AudioRecord.ERROR_BAD_VALUE),
                        int(AudioRecord.ERROR_INVALID_OPERATION),
                        int(AudioRecord.ERROR),
                    }:
                        raise RuntimeError(
                            "Android AudioRecord read failed "
                            f"with code {received}."
                        )

                    time.sleep(0.005)
                    continue

                # PCM16 frames must end on a complete sample boundary.
                received -= received % SAMPLE_WIDTH

                if received <= 0:
                    continue

                audio_bytes = bytes(
                    audio_buffer[:received]
                )

                # If 24 kHz capture was unavailable, AudioRecord is running
                # at 48 kHz. Downsample mono PCM16 by keeping every second
                # sample, producing the 24 kHz PCM required by Realtime.
                if capture_rate != SAMPLE_RATE:
                    samples = memoryview(
                        audio_bytes
                    ).cast("h")

                    downsampled = bytearray(
                        (len(samples) // 2)
                        * SAMPLE_WIDTH
                    )
                    out_samples = memoryview(
                        downsampled
                    ).cast("h")

                    output_count = min(
                        len(out_samples),
                        len(samples) // 2,
                    )

                    for index in range(output_count):
                        out_samples[index] = samples[
                            index * 2
                        ]

                    audio_bytes = bytes(
                        downsampled[
                            :output_count * SAMPLE_WIDTH
                        ]
                    )

                # Speaker/local-TTS echo protection: continue reading from
                # AudioRecord so Android's input buffer stays healthy, but
                # discard captured samples while microphone input is muted.
                if not self._microphone_enabled.is_set():
                    continue

                self._queue_microphone_audio(
                    audio_bytes
                )

        except Exception as error:
            if (
                self._conversation_active.is_set()
                and not self._stop_event.is_set()
            ):
                self._report_error(
                    "Realtime Android AudioRecord microphone failed",
                    error,
                )

        finally:
            if acoustic_echo_canceler is not None:
                try:
                    acoustic_echo_canceler.release()
                except Exception:
                    pass

            if recorder is not None:
                if recording_started:
                    try:
                        recorder.stop()
                    except Exception:
                        pass

                try:
                    recorder.release()
                except Exception:
                    pass

            if getattr(
                self,
                "_android_audio_record",
                None,
            ) is recorder:
                self._android_audio_record = None


    def _flush_android_speaker_audio(
        self,
    ):
        """
        Drop PCM already buffered by Android AudioTrack.

        AudioTrack.flush() discards pending stream data after playback has
        been paused. Resume play immediately so the worker can accept the
        next Realtime response without reopening the device.
        """
        if not IS_ANDROID:
            return

        track = None

        with self._android_audio_lock:
            track = self._android_audio_track

        if track is None:
            return

        try:
            track.pause()
        except Exception:
            pass

        try:
            track.flush()
        except Exception:
            pass

        try:
            track.play()
        except Exception:
            pass

    def _android_speaker_worker(
        self,
    ):
        """
        Android speaker playback using native AudioTrack.

        SDL2 audio is tied to the Kivy/SDL activity lifecycle and can pause
        when M12 moves to the background. AudioTrack is an Android platform
        audio object and remains usable while M12's microphone foreground
        service keeps the application active.
        """
        if self._stop_event.is_set() or self._retired.is_set():
            return

        track = None

        try:
            from jnius import autoclass

            AudioTrack = autoclass(
                "android.media.AudioTrack"
            )
            AudioTrackBuilder = autoclass(
                "android.media.AudioTrack$Builder"
            )
            AudioFormat = autoclass(
                "android.media.AudioFormat"
            )
            AudioFormatBuilder = autoclass(
                "android.media.AudioFormat$Builder"
            )
            AudioAttributes = autoclass(
                "android.media.AudioAttributes"
            )
            AudioAttributesBuilder = autoclass(
                "android.media.AudioAttributes$Builder"
            )

            channel_config = int(
                AudioFormat.CHANNEL_OUT_MONO
            )
            audio_format = int(
                AudioFormat.ENCODING_PCM_16BIT
            )

            min_buffer = int(
                AudioTrack.getMinBufferSize(
                    SAMPLE_RATE,
                    channel_config,
                    audio_format,
                )
            )

            if min_buffer <= 0:
                raise RuntimeError(
                    "Android AudioTrack does not support "
                    "24 kHz mono PCM16 output."
                )

            buffer_size = max(
                min_buffer * 2,
                SAMPLE_RATE
                * CHANNELS
                * SAMPLE_WIDTH
                // 2,
            )

            attributes = (
                AudioAttributesBuilder()
                .setUsage(
                    int(
                        AudioAttributes.USAGE_VOICE_COMMUNICATION
                    )
                )
                .setContentType(
                    int(
                        AudioAttributes.CONTENT_TYPE_SPEECH
                    )
                )
                .build()
            )

            output_format = (
                AudioFormatBuilder()
                .setEncoding(
                    audio_format
                )
                .setSampleRate(
                    SAMPLE_RATE
                )
                .setChannelMask(
                    channel_config
                )
                .build()
            )

            track = (
                AudioTrackBuilder()
                .setAudioAttributes(
                    attributes
                )
                .setAudioFormat(
                    output_format
                )
                .setBufferSizeInBytes(
                    buffer_size
                )
                .setTransferMode(
                    int(
                        AudioTrack.MODE_STREAM
                    )
                )
                .build()
            )

            if int(track.getState()) != int(
                AudioTrack.STATE_INITIALIZED
            ):
                raise RuntimeError(
                    "Android AudioTrack did not initialize."
                )

            with self._android_audio_lock:
                self._android_audio_track = track
                self._android_speaker_device = 0

            track.play()

            print(
                "[Realtime] Android AudioTrack speaker started."
            )

            while (
                not self._stop_event.is_set()
                and self._conversation_active.is_set()
            ):
                try:
                    audio_bytes = self._speaker_queue.get(
                        timeout=0.2
                    )
                except queue.Empty:
                    continue

                if audio_bytes is None:
                    break

                if not audio_bytes:
                    continue

                audio_buffer = bytearray(
                    audio_bytes
                )

                offset = 0
                total = len(
                    audio_buffer
                )

                while (
                    offset < total
                    and not self._stop_event.is_set()
                    and self._conversation_active.is_set()
                ):
                    written = int(
                        track.write(
                            audio_buffer,
                            offset,
                            total - offset,
                        )
                    )

                    if written > 0:
                        offset += written
                        continue

                    if written == 0:
                        time.sleep(0.005)
                        continue

                    raise RuntimeError(
                        "Android AudioTrack write failed "
                        f"with code {written}."
                    )

        except Exception as error:
            if (
                self._conversation_active.is_set()
                and not self._stop_event.is_set()
            ):
                self._report_error(
                    "Realtime Android AudioTrack speaker failed",
                    error,
                )

        finally:
            if track is not None:
                try:
                    track.pause()
                except Exception:
                    pass

                try:
                    track.flush()
                except Exception:
                    pass

                try:
                    track.stop()
                except Exception:
                    pass

                try:
                    track.release()
                except Exception:
                    pass

            with self._android_audio_lock:
                if self._android_audio_track is track:
                    self._android_audio_track = None

                self._android_speaker_device = 0

    @staticmethod
    def _parse_pactl_short_stream_ids(output, sample_marker):
        """Return pactl stream IDs whose short row matches sample_marker."""
        stream_ids = set()

        for line in str(output or "").splitlines():
            parts = line.split()
            if not parts:
                continue

            if sample_marker not in line:
                continue

            try:
                stream_ids.add(int(parts[0]))
            except (TypeError, ValueError):
                continue

        return stream_ids

    def _linux_audio_stream_ids(self, stream_type):
        """Snapshot M12-format PipeWire/Pulse stream IDs on Linux."""
        if IS_ANDROID or kivy_platform != "linux":
            return set()

        try:
            output = self._run_pactl(
                "list", "short", stream_type, timeout=2.0
            )
        except Exception:
            return set()

        return self._parse_pactl_short_stream_ids(
            output,
            "s16le 1ch 24000Hz",
        )

    def _route_linux_output_stream(self, previous_ids):
        """Route only the newly opened M12 speaker stream through AEC."""
        if not self._linux_aec_active:
            return

        try:
            current_ids = self._linux_audio_stream_ids("sink-inputs")
            new_ids = sorted(current_ids - set(previous_ids or ()))

            if len(new_ids) != 1:
                print(
                    "[Realtime] Linux AEC speaker stream not uniquely identified."
                )
                return

            stream_id = str(new_ids[0])
            self._run_pactl(
                "move-sink-input",
                stream_id,
                "echo-cancel-sink",
            )
            self._run_pactl(
                "set-sink-input-volume",
                stream_id,
                "100%",
            )
            print(
                "[Realtime] Linux speaker routed through echo-cancel-sink "
                "at 100% gain."
            )
        except Exception as error:
            print(
                "[Realtime] Linux speaker AEC routing failed: "
                f"{type(error).__name__}: {error}"
            )

    def _route_linux_input_stream(self, previous_ids):
        """Route only the newly opened M12 mic through AEC at unity gain."""
        if not self._linux_aec_active:
            return

        try:
            current_ids = self._linux_audio_stream_ids("source-outputs")
            new_ids = sorted(current_ids - set(previous_ids or ()))

            if len(new_ids) != 1:
                print(
                    "[Realtime] Linux AEC microphone stream not uniquely identified."
                )
                return

            stream_id = str(new_ids[0])
            self._run_pactl(
                "move-source-output",
                stream_id,
                "echo-cancel-source",
            )
            self._run_pactl(
                "set-source-output-volume",
                stream_id,
                "100%",
            )
            print(
                "[Realtime] Linux microphone routed through echo-cancel-source "
                "at 100% gain."
            )
        except Exception as error:
            print(
                "[Realtime] Linux microphone AEC routing failed: "
                f"{type(error).__name__}: {error}"
            )

    def _should_use_macos_aec(
        self,
    ):
        """
        Use Apple Voice Processing only on macOS when Speaker Echo
        Protection is OFF. Protection ON keeps the existing mic-pause path.
        """
        if IS_ANDROID or kivy_platform != "macosx":
            return False

        return not self._refresh_echo_protection_setting()

    def _mac_aec_microphone_audio(
        self,
        audio_bytes,
    ):
        if (
            not self._conversation_active.is_set()
            or not self._microphone_enabled.is_set()
            or self._stop_event.is_set()
        ):
            return

        self._queue_microphone_audio(
            audio_bytes
        )

    def _ensure_macos_aec(
        self,
    ):
        if not self._should_use_macos_aec():
            return False

        with self._mac_aec_lock:
            backend = self._mac_aec_backend

            if backend is not None and backend.is_running:
                return True

            try:
                from utils.macos_aec import MacOSAECBackend

                backend = MacOSAECBackend(
                    on_microphone_audio=(
                        self._mac_aec_microphone_audio
                    )
                )

                if not backend.start():
                    raise RuntimeError(
                        "macOS AEC backend did not start."
                    )

                self._mac_aec_backend = backend

            except Exception as error:
                self._mac_aec_backend = None
                raise RuntimeError(
                    "Unable to start macOS Apple Voice Processing AEC: "
                    f"{error}"
                ) from error

            print(
                "[Realtime] macOS Apple Voice Processing AEC active."
            )
            return True

    def _stop_macos_aec(
        self,
    ):
        with self._mac_aec_lock:
            backend = self._mac_aec_backend
            self._mac_aec_backend = None

        if backend is None:
            return

        try:
            backend.stop()
        except Exception as error:
            print(
                "[Realtime] macOS AEC stop failed: "
                f"{type(error).__name__}: {error}"
            )

        print(
            "[Realtime] macOS Apple Voice Processing AEC stopped."
        )

    def _macos_aec_speaker_worker(
        self,
    ):
        if self._stop_event.is_set() or self._retired.is_set():
            return

        try:
            if not self._ensure_macos_aec():
                return

            while (
                not self._stop_event.is_set()
                and self._conversation_active.is_set()
            ):
                try:
                    audio_bytes = self._speaker_queue.get(
                        timeout=0.2
                    )
                except queue.Empty:
                    continue

                if audio_bytes is None:
                    break

                if not audio_bytes:
                    continue

                backend = self._mac_aec_backend
                if backend is None:
                    break

                backend.write_playback(
                    audio_bytes
                )

        except Exception as error:
            if (
                self._conversation_active.is_set()
                and not self._stop_event.is_set()
            ):
                self._report_error(
                    "Realtime macOS speaker failed",
                    error,
                )


    def _start_microphone(
        self,
    ):
        if self._stop_event.is_set() or self._retired.is_set():
            return
        self._microphone_enabled.set()

        if self._should_use_macos_aec():
            self._ensure_macos_aec()
            return

        if IS_ANDROID:
            if (
                self._android_mic_thread is not None
                and self._android_mic_thread.is_alive()
            ):
                return

            self._check_android_microphone_permission()

            self._android_mic_thread = threading.Thread(
                target=self._android_microphone_worker,
                name="M12RealtimeAndroidMic",
                daemon=True,
            )
            self._android_mic_thread.start()
            return

        if not SOUNDDEVICE_AVAILABLE:
            raise RuntimeError(
                "Microphone audio is unavailable because "
                "sounddevice/PortAudio is not available. "
                + SOUNDDEVICE_ERROR
            )

        if self._input_stream is not None:
            return

        linux_input_ids = self._linux_audio_stream_ids(
            "source-outputs"
        )

        try:
            self._input_stream = (
                sd.RawInputStream(
                    samplerate=SAMPLE_RATE,
                    blocksize=INPUT_FRAMES,
                    channels=CHANNELS,
                    dtype="int16",
                    callback=(
                        self._microphone_callback
                    ),
                )
            )

            if self._stop_event.is_set():
                self._stop_microphone()
                return
            self._input_stream.start()
            self._route_linux_input_stream(
                linux_input_ids
            )

        except Exception as error:
            self._input_stream = None

            raise RuntimeError(
                "Unable to start microphone at "
                f"{SAMPLE_RATE} Hz: {error}"
            ) from error

    def _stop_microphone(
        self,
    ):
        self._microphone_enabled.clear()

        if (
            kivy_platform == "macosx"
            and self._mac_aec_backend is not None
        ):
            return

        if IS_ANDROID:
            thread = self._android_mic_thread

            if (
                thread is not None
                and thread.is_alive()
                and thread is not threading.current_thread()
            ):
                thread.join(timeout=1.0)

            self._android_mic_thread = None
            return

        stream = self._input_stream
        self._input_stream = None

        if stream is None:
            return

        try:
            stream.stop()
        except Exception:
            pass

        try:
            stream.close()
        except Exception:
            pass

    def _queue_microphone_audio(
        self,
        audio_bytes,
    ):
        if self._stop_event.is_set() or self._retired.is_set():
            return

        audio_bytes = bytes(audio_bytes)

        with self._music_recognition_lock:
            if self._music_recognition_capture_active:
                remaining = (
                    self._music_recognition_target_bytes
                    - len(self._music_recognition_audio)
                )

                if remaining > 0:
                    self._music_recognition_audio.extend(
                        audio_bytes[:remaining]
                    )

                if (
                    len(self._music_recognition_audio)
                    >= self._music_recognition_target_bytes
                ):
                    self._music_recognition_capture_done.set()

                # During the sample, music PCM belongs only to Music
                # Recognition. Do not send it to normal Realtime VAD/STT.
                return

        try:
            self._microphone_queue.put_nowait(
                audio_bytes
            )

        except queue.Full:
            try:
                self._microphone_queue.get_nowait()
            except queue.Empty:
                pass

            try:
                self._microphone_queue.put_nowait(
                    audio_bytes
                )
            except queue.Full:
                pass

    def _microphone_callback(
        self,
        indata,
        frames,
        time_info,
        status,
    ):
        if status:
            print(
                f"Realtime microphone status: {status}"
            )

        if (
            not self._conversation_active.is_set()
            or not self._microphone_enabled.is_set()
        ):
            return

        audio_bytes = bytes(indata)

        self._queue_microphone_audio(
            audio_bytes
        )

    def _start_speaker(
        self,
    ):
        if self._stop_event.is_set() or self._retired.is_set():
            return
        if (
            self._speaker_thread is not None
            and self._speaker_thread.is_alive()
        ):
            return

        self._speaker_thread = threading.Thread(
            target=self._speaker_worker,
            name="M12RealtimeSpeaker",
            daemon=True,
        )

        self._speaker_thread.start()

    def _stop_speaker(
        self,
    ):
        self._drain_queue(self._speaker_queue)
        if self._stop_event.is_set():
            stream = self._output_stream
            if stream is not None:
                try:
                    stream.abort()
                except Exception:
                    pass
            if IS_ANDROID:
                self._flush_android_speaker_audio()
        try:
            self._speaker_queue.put_nowait(
                None
            )
        except queue.Full:
            self._drain_queue(
                self._speaker_queue
            )
            try:
                self._speaker_queue.put_nowait(
                    None
                )
            except queue.Full:
                pass

        thread = self._speaker_thread

        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=2.0)

        self._speaker_thread = None
        self._stop_macos_aec()

    def _speaker_worker(
        self,
    ):
        if self._stop_event.is_set() or self._retired.is_set():
            return

        if IS_ANDROID:
            self._android_speaker_worker()
            return

        if self._should_use_macos_aec():
            self._macos_aec_speaker_worker()
            return

        if not SOUNDDEVICE_AVAILABLE:
            self._report_error(
                "Realtime speaker unavailable",
                RuntimeError(
                    "sounddevice/PortAudio is not available. "
                    + SOUNDDEVICE_ERROR
                ),
            )
            return

        linux_output_ids = self._linux_audio_stream_ids(
            "sink-inputs"
        )

        try:
            self._output_stream = (
                sd.RawOutputStream(
                    samplerate=SAMPLE_RATE,
                    blocksize=0,
                    channels=CHANNELS,
                    dtype="int16",
                )
            )

            if self._stop_event.is_set():
                return
            self._output_stream.start()
            self._route_linux_output_stream(
                linux_output_ids
            )

            while (
                not self._stop_event.is_set()
                and self._conversation_active.is_set()
            ):
                try:
                    audio_bytes = (
                        self._speaker_queue.get(
                            timeout=0.2
                        )
                    )
                except queue.Empty:
                    continue

                if audio_bytes is None or self._stop_event.is_set():
                    break

                self._output_stream.write(
                    audio_bytes
                )

        except Exception as error:
            self._report_error(
                "Realtime speaker failed",
                error,
            )

        finally:
            stream = self._output_stream
            self._output_stream = None

            if stream is not None:
                try:
                    if self._stop_event.is_set():
                        stream.abort()
                    else:
                        stream.stop()
                except Exception:
                    pass

                try:
                    stream.close()
                except Exception:
                    pass

    def _queue_speaker_audio(
        self,
        audio_bytes,
    ):
        if self._stop_event.is_set() or self._retired.is_set():
            return

        try:
            byte_count = len(
                audio_bytes or b""
            )
        except Exception:
            byte_count = 0

        if byte_count > 0:
            bytes_per_second = (
                SAMPLE_RATE
                * CHANNELS
                * SAMPLE_WIDTH
            )
            duration = (
                float(byte_count)
                / float(bytes_per_second)
            )

            now = time.monotonic()

            with self._speaker_timing_lock:
                start_at = max(
                    now,
                    self._speaker_playback_until,
                )
                self._speaker_playback_until = (
                    start_at + duration
                )

        try:
            self._speaker_queue.put_nowait(
                audio_bytes
            )

        except queue.Full:
            try:
                self._speaker_queue.get_nowait()
            except queue.Empty:
                pass

            try:
                self._speaker_queue.put_nowait(
                    audio_bytes
                )
            except queue.Full:
                pass

    async def _wait_for_stop(
        self,
    ):
        while not self._stop_event.is_set():
            await asyncio.sleep(0.1)

    async def _request_shutdown(
        self,
    ):
        if self._send_queue is not None:
            await self._send_queue.put(None)

    def _clear_audio_queues(
        self,
    ):
        self._drain_queue(
            self._microphone_queue
        )
        self._drain_queue(
            self._speaker_queue
        )

        with self._speaker_timing_lock:
            self._speaker_playback_until = 0.0

    @staticmethod
    def _drain_queue(
        target_queue,
    ):
        while True:
            try:
                target_queue.get_nowait()
            except queue.Empty:
                break

    def _route_local_request(
        self,
        transcript,
    ):
        """Return (handled, answer) from the M12 local router callback."""
        if self.on_local_request is None:
            return False, ""

        try:
            result = self.on_local_request(
                str(transcript)
            )

            if (
                isinstance(result, tuple)
                and len(result) >= 2
            ):
                handled = bool(result[0])
                answer = str(result[1] or "").strip()
                return handled, answer

            return False, ""

        except Exception as error:
            print(
                "Realtime local-router callback error: "
                f"{type(error).__name__}: {error}"
            )
            return False, ""

    def _emit_local_answer(
        self,
        answer,
    ):
        text = str(answer or "").strip()

        if not text:
            return

        if self.on_local_answer is not None:
            try:
                self.on_local_answer(text)
                return
            except Exception as error:
                print(
                    "Realtime local-answer callback error: "
                    f"{type(error).__name__}: {error}"
                )

        print(
            f"\n[M12 LOCAL] {text}"
        )

    def _emit_local_speech_done(
        self,
    ):
        if self.on_local_speech_done is None:
            return

        try:
            self.on_local_speech_done()
        except Exception as error:
            print(
                "Realtime local speech done callback error: "
                f"{type(error).__name__}: {error}"
            )

    def _emit_status(
        self,
        message,
    ):
        text = str(message)

        if self.on_status is not None:
            try:
                self.on_status(text)
                return
            except Exception as error:
                print(
                    "Realtime status callback error: "
                    f"{error}"
                )

        print(
            f"[STATUS] {text}"
        )

    def _emit_user_transcript(
        self,
        transcript,
    ):
        if self.on_user_transcript is not None:
            try:
                self.on_user_transcript(
                    str(transcript)
                )
                return
            except Exception as error:
                print(
                    "Realtime transcript callback error: "
                    f"{error}"
                )

        print(
            f"\n[YOU] {transcript}"
        )

    def _emit_text_delta(
        self,
        delta,
    ):
        if self.on_text_delta is not None:
            try:
                self.on_text_delta(
                    str(delta)
                )
                return
            except Exception as error:
                print(
                    "Realtime delta callback error: "
                    f"{error}"
                )

        print(
            str(delta),
            end="",
            flush=True,
        )

    def _emit_text_done(
        self,
        text,
    ):
        if self.on_text_done is not None:
            try:
                self.on_text_done(
                    str(text)
                )
                return
            except Exception as error:
                print(
                    "Realtime done callback error: "
                    f"{error}"
                )

        print()

    def _emit_speech_started(
        self,
    ):
        # Clear audio that has not yet played when the user interrupts.
        self._assistant_speaking.clear()
        self._drain_queue(
            self._speaker_queue
        )

        if self.on_speech_started is not None:
            try:
                self.on_speech_started()
                return
            except Exception as error:
                print(
                    "Realtime speech-start callback error: "
                    f"{error}"
                )

        print(
            "\n[LISTENING] Speech started."
        )

    def _emit_speech_stopped(
        self,
    ):
        if self.on_speech_stopped is not None:
            try:
                self.on_speech_stopped()
                return
            except Exception as error:
                print(
                    "Realtime speech-stop callback error: "
                    f"{error}"
                )

        print(
            "[THINKING] Speech stopped."
        )

    @staticmethod
    def _redact_image_error(message):
        text = str(message)
        if "data:image/" in text.lower():
            return "Realtime image request error (image data omitted)."
        return text

    def _emit_error(
        self,
        message,
    ):
        message = self._redact_image_error(message)
        if self.on_error is not None:
            try:
                self.on_error(
                    str(message)
                )
                return
            except Exception as error:
                print(
                    "Realtime error callback error: "
                    f"{error}"
                )

        print(
            f"[ERROR] {message}"
        )

    def _report_error(
        self,
        prefix,
        error,
    ):
        message = (
            f"{prefix}: "
            f"{type(error).__name__}: {error}"
        )

        message = self._redact_image_error(message)
        self._last_error = message
        self._emit_error(
            message
        )


def run_audio_test():
    """
    Standalone microphone and speaker test.

    Steps:
        1. Connect to Realtime.
        2. Start microphone and speaker.
        3. Speak one short question.
        4. Server VAD detects the end of speech.
        5. Ace answers through the speakers.
        6. Press Enter to stop the test.
    """
    print(
        "Starting M12 Realtime audio test..."
    )
    print(
        "Use headphones if possible to avoid speaker echo."
    )

    service = RealtimeVoiceService()

    try:
        connected = service.start(
            wait_until_ready=True,
            timeout=20.0,
        )

        if not connected:
            raise RuntimeError(
                "Realtime connection did not become ready. "
                f"{service.last_error}"
            )

        service.start_conversation()

        print()
        print(
            "Speak naturally. For example:"
        )
        print(
            '  "What is two plus two?"'
        )
        print()
        input(
            "Press Enter after you hear Ace answer..."
        )

    finally:
        service.stop()


if __name__ == "__main__":
    run_audio_test()