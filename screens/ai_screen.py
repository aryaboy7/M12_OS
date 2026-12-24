import json
import math
import base64
import queue
import re
import threading
import subprocess
import sys
import ssl
import urllib.parse
import urllib.request
import webbrowser
from kivy.utils import platform
from datetime import datetime
from pathlib import Path

import certifi

from kivy.clock import Clock
from kivy.core.clipboard import Clipboard
from kivy.graphics import Color, Ellipse, RoundedRectangle
from kivy.utils import escape_markup

from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.label import Label
from kivy.uix.image import AsyncImage, Image
from kivy.uix.gridlayout import GridLayout
from kivy.uix.popup import Popup
from kivy.uix.screenmanager import Screen
from kivy.uix.scrollview import ScrollView
from kivy.uix.textinput import TextInput
from kivy.uix.widget import Widget

from services.ai_actions import AIActions
from services.ai_router import AIRouter
from services.ai_session_memory import get_ai_session_memory
from services.realtime_voice_service import RealtimeVoiceService
from services.voice_service import VoiceService
from services.photo_attachment import (AndroidPhotoPicker, prepare_desktop_image,
                                       linux_camera_devices, capture_linux_camera_photo,
                                       LinuxCameraPreview, prepare_linux_camera_frame,
                                       desktop_gallery_entries, prepare_gallery_thumbnail)
from utils.system_header import create_system_header
from utils.ui_scale import font, height, ai_layout

BASE_DIR = Path(__file__).resolve().parent.parent
AI_SETTINGS_FILE = BASE_DIR / "config" / "ai_settings.json"
AI_CONVERSATION_FILE = BASE_DIR / "data" / "ai" / "conversation_history.txt"

VOICE_LANGUAGES = (
    ("en", "English"),
    ("ru", "Russian"),
    ("auto", "Auto"),
)


class _RecordingMeter(Widget):
    """Modern 12-dot circular activity indicator for music recording."""

    DOT_COUNT = 12

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._phase = 0
        self._dot_colors = []
        self._dots = []

        with self.canvas:
            for index in range(self.DOT_COUNT):
                dot_color = Color(
                    0.92,
                    0.96,
                    1.0,
                    0.16,
                )
                dot = Ellipse(
                    pos=(0, 0),
                    size=(1, 1),
                )
                self._dot_colors.append(dot_color)
                self._dots.append(dot)

        self.bind(
            pos=self._update_spinner_geometry,
            size=self._update_spinner_geometry,
        )
        Clock.schedule_once(
            self._update_spinner_geometry,
            0,
        )
        self._update_dot_brightness()

    def _update_spinner_geometry(
        self,
        *args,
    ):
        radius = max(
            height(24),
            min(
                self.width,
                self.height,
                height(92),
            ) * 0.34,
        )

        dot_size = max(
            height(7),
            radius * 0.18,
        )

        center_x = self.center_x
        center_y = self.center_y

        for index, dot in enumerate(self._dots):
            angle = math.radians(
                90.0 - (360.0 * index / self.DOT_COUNT)
            )
            dot_center_x = center_x + radius * math.cos(angle)
            dot_center_y = center_y + radius * math.sin(angle)

            dot.size = (
                dot_size,
                dot_size,
            )
            dot.pos = (
                dot_center_x - dot_size / 2.0,
                dot_center_y - dot_size / 2.0,
            )

    def _update_dot_brightness(
        self,
    ):
        alpha_tail = (
            1.00,
            0.78,
            0.60,
            0.46,
            0.34,
            0.26,
            0.20,
            0.16,
            0.13,
            0.11,
            0.10,
            0.09,
        )

        for index, dot_color in enumerate(self._dot_colors):
            distance = (
                index - self._phase
            ) % self.DOT_COUNT
            dot_color.rgba = (
                0.92,
                0.96,
                1.0,
                alpha_tail[distance],
            )

    def advance(
        self,
    ):
        self._phase = (
            self._phase + 1
        ) % self.DOT_COUNT
        self._update_dot_brightness()


class AIScreen(Screen):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)

        self.return_screen = "home"

        # Keep one router alive so AI conversation memory remains.
        self.ai_router = AIRouter()

        # Voice service is created only when it is first needed.
        self.voice_service = None
        self.realtime_voice_service = None
        self.realtime_voice_active = False
        self.realtime_voice_connecting = False
        self._voice_generation = 0
        self._voice_stopping = False
        self._voice_stop_popup = None
        self.realtime_answer_active = False
        self.realtime_answer_text = ""
        self.realtime_local_speech_active = False
        self.realtime_typed_request_active = False
        self._pending_photo = None
        self._photo_selecting = False
        self._photo_sending = False
        self._photo_disposed = False
        self._photo_picker = None
        self._linux_camera_device = None
        self._linux_camera_cancel = None

        # Temporary Music Recognition recording popup.
        # This is UI-only state; the 7-second audio capture remains owned by
        # RealtimeVoiceService.
        self._music_recording_popup = None
        self._music_recording_meter_widget = None
        self._music_recording_meter_event = None
        self._music_recording_close_event = None

        # Web-search activity panel. Reuse the same 12-dot activity meter
        # as Music Recognition, but keep independent state so the two
        # workflows cannot interfere with one another.
        self._web_search_popup = None
        self._web_search_meter_widget = None
        self._web_search_meter_event = None

        self.session_memory = get_ai_session_memory()

        self.voice_is_busy = False
        self.ai_is_busy = False
        self.continuous_voice = False
        self.setting_voice_text = False
        self.speech_is_busy = False

        # Streaming answer and speech-queue state.
        self.streaming_answer = ""
        self.streaming_spoken_length = 0
        self.speech_queue = None

        # Throttle chat redraws so the selectable TextInput does not flicker
        # while streaming many small AI deltas.
        self._chat_refresh_event = None
        self._chat_refresh_pending = False
        self._chat_auto_follow = True
        self._log_auto_follow = True
        self._conversation_save_event = None

        # AI Mode is the default. In AI Mode every message goes to AI.
        # Control Mode is used only for M12 application commands.
        self.control_mode = False
        self.navigation_history = []

        # Full-screen System Log state. Existing status assignments are
        # captured automatically through the voice_status text binding.
        self.system_log_lines = []
        self._last_system_status = ""
        self._system_log_limit = 100

        self.voice_language = (
            self.load_voice_language()
        )

        self.chat_text = self.load_conversation_history()

        # ImageSkill popup-gallery state.
        # Images are shown in a popup so Conversation/System Log sizing
        # remains exactly the same as the stable AI screen.
        self.current_image_items = []
        self.current_image_query = ""

        # ---------------------------------------------------------
        # Responsive AI layout
        # ---------------------------------------------------------
        # All device/profile-specific AI sizing lives in utils/ui_scale.py.
        ai_ui = ai_layout()

        screen_padding = ai_ui["screen_padding"]
        screen_spacing = ai_ui["screen_spacing"]
        mode_hint = ai_ui["mode_hint"]
        section_title_hint = ai_ui["section_title_hint"]
        chat_hint = ai_ui["chat_hint"]
        input_hint = ai_ui["input_hint"]
        message_buttons_hint = ai_ui["message_buttons_hint"]
        log_hint = ai_ui["log_hint"]
        log_buttons_hint = ai_ui["log_buttons_hint"]
        back_hint = ai_ui["back_hint"]

        root = BoxLayout(
            orientation="vertical",
            padding=height(screen_padding),
            spacing=height(screen_spacing),
        )

        # ---------------------------------------------------------
        # Permanent M12 system header and screen navigation
        # ---------------------------------------------------------
        self.system_header = create_system_header(
            title="AI Assistant",
            back_callback=self.go_back,
            status_provider=self.get_system_status_text,
            ai_active=True,
        )
        self.back_btn = self.system_header.back_button
        root.add_widget(self.system_header)

        # ---------------------------------------------------------
        # Hidden status state
        # ---------------------------------------------------------
        # Keep voice_status for all existing AI and voice logic, but do
        # not show the old one-line status control. Every status change
        # is written to the selectable System Log below.
        self.voice_status = TextInput(
            text="Voice ready",
            readonly=True,
            multiline=False,
            cursor_blink=False,
            size_hint=(None, None),
            size=(0, 0),
            opacity=0,
            disabled=True,
        )

        self.voice_status.bind(
            text=self.on_voice_status_changed
        )

        # ---------------------------------------------------------
        # AI / Control mode and voice-language switches
        # ---------------------------------------------------------
        mode_language_row = BoxLayout(
            orientation="horizontal",
            spacing=height(8),
            size_hint=(1, mode_hint),
        )

        self.mode_btn = Button(
            text="Mode: AI",
            font_size=ai_ui["mode_font"],
            background_normal="",
        )
        self.mode_btn.bind(
            on_press=self.toggle_mode
        )
        mode_language_row.add_widget(
            self.mode_btn
        )

        self.language_btn = Button(
            text="Language: English",
            font_size=ai_ui["mode_font"],
            background_normal="",
            background_color=(
                0.25,
                0.38,
                0.55,
                1,
            ),
        )
        self.language_btn.bind(
            on_press=self.cycle_voice_language
        )
        mode_language_row.add_widget(
            self.language_btn
        )

        root.add_widget(
            mode_language_row
        )

        # ---------------------------------------------------------
        # Conversation
        # ---------------------------------------------------------
        conversation_title = Label(
            text="Conversation",
            font_size=ai_ui["section_font"],
            bold=True,
            size_hint=(1, section_title_hint),
            halign="left",
            valign="middle",
        )
        conversation_title.bind(
            size=lambda instance, value: setattr(
                instance,
                "text_size",
                value,
            )
        )
        root.add_widget(conversation_title)

        # Small conversation blocks support clickable URLs and inline photos
        # on every Kivy platform, and avoid oversized Android text textures.
        self.chat_scroll = ScrollView(
            size_hint=(1, chat_hint), do_scroll_x=False, do_scroll_y=True,
            bar_width=height(8), scroll_type=["content", "bars"],
        )
        self.chat_messages = GridLayout(
            cols=1, size_hint_y=None, spacing=height(4),
            padding=(height(6), height(6)),
        )
        self.chat_messages.bind(minimum_height=self.chat_messages.setter("height"))
        self._android_chat_labels = []
        self._chat_photo_widgets = {}
        self._chat_photo_render_revision = -1
        self.chat_scroll.bind(on_touch_down=self.on_chat_touch_down)
        self.chat_scroll.add_widget(self.chat_messages)
        root.add_widget(self.chat_scroll)
        self.chat_view = self.chat_messages
        self.render_chat_text()

        # ---------------------------------------------------------
        # Message input
        # ---------------------------------------------------------
        # ---------------------------------------------------------
        # Message input + Send button
        # ---------------------------------------------------------
        message_input_row = BoxLayout(
            orientation="horizontal",
            spacing=height(6),
            size_hint=(1, input_hint),
        )

        # The desktop attachment preview takes space from proportional rows.
        # Reserve a readable text line even with a photo and system log visible.
        input_padding_y = height(8) if platform == "linux" else height(12)
        if platform == "linux":
            message_input_row.size_hint_y = None
            message_input_row.height = max(
                height(56), math.ceil(ai_ui["input_font"] * 1.5 + 2 * input_padding_y)
            )
        self.message_input = TextInput(
            hint_text="Type a message or press Voice...",
            font_size=ai_ui["input_font"],
            multiline=True,
            size_hint_x=0.82,
            padding=(
                height(12),
                input_padding_y,
            ),
        )

        self.message_input.bind(
            text=self.on_message_text_changed
        )

        self.send_btn = Button(
            text="Send",
            font_size=ai_ui["message_button_font"],
            size_hint_x=0.18,
            background_normal="",
            background_color=(
                0.10,
                0.40,
                0.30,
                1,
            ),
        )
        self.send_btn.bind(
            on_press=self.send_message
        )

        message_input_row.add_widget(
            self.message_input
        )
        message_input_row.add_widget(
            self.send_btn
        )

        root.add_widget(
            message_input_row
        )

        # A small attachment toolbar and a preview row which is visible
        # only when a picture is ready. No image is sent by selecting it.
        photo_toolbar = BoxLayout(
            orientation="horizontal", spacing=height(6), size_hint=(1, 0.065))
        self.camera_btn = Button(text="Camera", font_size=ai_ui["message_button_font"])
        self.gallery_btn = Button(text="Gallery", font_size=ai_ui["message_button_font"])
        self.camera_btn.bind(on_release=lambda *_: self.open_photo_picker("camera"))
        self.gallery_btn.bind(on_release=lambda *_: self.open_photo_picker("gallery"))
        photo_toolbar.add_widget(self.camera_btn)
        photo_toolbar.add_widget(self.gallery_btn)
        self.uploaded_photo_btn = Button(
            text="Show Uploaded Photo", disabled=True, size_hint_x=1.6,
            font_size=min(ai_ui["message_button_font"], font(14)) if platform == "android" else ai_ui["message_button_font"],
        )
        self.uploaded_photo_btn.bind(on_release=self._show_uploaded_photo_button)
        photo_toolbar.add_widget(self.uploaded_photo_btn)
        root.add_widget(photo_toolbar)

        self.photo_panel = BoxLayout(orientation="horizontal", spacing=height(5),
                                     size_hint_y=None, height=0, opacity=0, disabled=True)
        self.photo_preview = Image(size_hint_x=0.20, fit_mode="contain", nocache=True)
        self.photo_label = Label(text="", size_hint_x=0.30,
                                 font_size=ai_ui["message_button_font"],
                                 halign="center", valign="middle")
        self.photo_label.bind(size=lambda widget, size: setattr(widget, "text_size", size))
        self.photo_voice_btn = Button(text="Ask by Voice", size_hint_x=0.30,
                                     font_size=ai_ui["message_button_font"])
        self.photo_remove_btn = Button(text="Remove", size_hint_x=0.20,
                                      font_size=ai_ui["message_button_font"])
        self.photo_voice_btn.bind(on_release=lambda *_: self.send_attached_photo(by_voice=True))
        self.photo_remove_btn.bind(on_release=lambda *_: self.remove_pending_photo())
        for widget in (self.photo_preview, self.photo_label, self.photo_voice_btn,
                       self.photo_remove_btn):
            self.photo_panel.add_widget(widget)
        root.add_widget(self.photo_panel)

        # Initialize mode colors and the input hint only after
        # message_input exists.
        self.update_mode_button()
        self.update_language_button()

        # ---------------------------------------------------------
        # Message controls
        #
        # Columns line up with System Log controls:
        # Voice      | Clear Messages | Copy Messages
        # Save Log   | Clear Log      | Copy Log
        # ---------------------------------------------------------
        message_buttons = BoxLayout(
            orientation="horizontal",
            spacing=height(8),
            size_hint=(1, message_buttons_hint),
        )

        self.voice_btn = Button(
            text="Voice",
            font_size=ai_ui["message_button_font"],
            background_normal="",
            background_color=(
                0.20,
                0.32,
                0.72,
                1,
            ),
        )
        self.voice_btn.bind(
            on_press=self.start_voice_input
        )
        message_buttons.add_widget(
            self.voice_btn
        )

        self.clear_btn = Button(
            text="Clear Messages",
            font_size=ai_ui["message_button_font"],
            background_normal="",
            background_color=(
                0.35,
                0.20,
                0.20,
                1,
            ),
        )
        self.clear_btn.bind(
            on_press=self.clear_chat
        )
        message_buttons.add_widget(
            self.clear_btn
        )

        self.copy_btn = Button(
            text="Copy Messages",
            font_size=ai_ui["message_button_font"],
            background_normal="",
            background_color=(
                0.25,
                0.28,
                0.38,
                1,
            ),
        )
        self.copy_btn.bind(
            on_press=self.copy_chat_text
        )
        message_buttons.add_widget(
            self.copy_btn
        )

        root.add_widget(message_buttons)

        # ---------------------------------------------------------
        # System Log
        # ---------------------------------------------------------
        system_log_title = Label(
            text="System Log",
            font_size=ai_ui["section_font"],
            bold=True,
            size_hint=(1, section_title_hint),
            halign="left",
            valign="middle",
        )
        system_log_title.bind(
            size=lambda instance, value: setattr(
                instance,
                "text_size",
                value,
            )
        )
        root.add_widget(system_log_title)

        if platform == "android":
            self.system_log_scroll = ScrollView(
                size_hint=(1, log_hint),
                do_scroll_x=False,
                do_scroll_y=True,
                bar_width=height(8),
                scroll_type=["content", "bars"],
            )

            self.system_log_label = Label(
                text="",
                font_size=ai_ui["log_font"],
                size_hint_y=None,
                halign="left",
                valign="top",
                color=(
                    0.82,
                    0.88,
                    0.92,
                    1,
                ),
                padding=(
                    height(10),
                    height(8),
                ),
            )

            self.system_log_label.bind(
                width=self._update_system_log_label_width,
                texture_size=self._update_system_log_label_height,
            )

            self.system_log_scroll.bind(
                on_touch_down=self.on_system_log_touch_down
            )

            self.system_log_scroll.add_widget(
                self.system_log_label
            )

            root.add_widget(
                self.system_log_scroll
            )

            self.system_log_view = self.system_log_label

        else:
            self.system_log_view = TextInput(
                text="",
                readonly=True,
                multiline=True,
                cursor_blink=False,
                font_size=ai_ui["log_font"],
                size_hint=(1, log_hint),
                padding=(
                    height(10),
                    height(8),
                ),
                background_color=(
                    0.025,
                    0.03,
                    0.05,
                    1,
                ),
                foreground_color=(
                    0.82,
                    0.88,
                    0.92,
                    1,
                ),
                selection_color=(
                    0.20,
                    0.45,
                    0.75,
                    0.65,
                ),
                use_bubble=True,
                use_handles=True,
                scroll_from_swipe=True,
                scroll_distance=height(12),
                scroll_timeout=150,
            )

            self.system_log_view.bind(
                on_touch_down=self.on_system_log_touch_down
            )

            root.add_widget(self.system_log_view)

        # ---------------------------------------------------------
        # System Log controls
        # ---------------------------------------------------------
        system_log_buttons = BoxLayout(
            orientation="horizontal",
            spacing=height(8),
            size_hint=(1, log_buttons_hint),
        )

        self.save_log_btn = Button(
            text="Save Log",
            font_size=ai_ui["log_button_font"],
            background_normal="",
            background_color=(
                0.20,
                0.38,
                0.30,
                1,
            ),
        )
        self.save_log_btn.bind(
            on_press=self.save_system_log
        )
        system_log_buttons.add_widget(
            self.save_log_btn
        )

        self.clear_log_btn = Button(
            text="Clear Log",
            font_size=ai_ui["log_button_font"],
            background_normal="",
            background_color=(
                0.35,
                0.20,
                0.20,
                1,
            ),
        )
        self.clear_log_btn.bind(
            on_press=self.clear_system_log
        )
        system_log_buttons.add_widget(
            self.clear_log_btn
        )

        self.copy_log_btn = Button(
            text="Copy Log",
            font_size=ai_ui["log_button_font"],
            background_normal="",
            background_color=(
                0.25,
                0.28,
                0.38,
                1,
            ),
        )
        self.copy_log_btn.bind(
            on_press=self.copy_system_log
        )
        system_log_buttons.add_widget(
            self.copy_log_btn
        )

        root.add_widget(system_log_buttons)

        # ---------------------------------------------------------
        # Back
        # ---------------------------------------------------------
        self.back_btn = Button(
            text="< Back",
            font_size=ai_ui["back_font"],
            size_hint=(1, back_hint),
            background_normal="",
            background_color=(
                0.10,
                0.15,
                0.25,
                1,
            ),
        )

        self.back_btn.bind(
            on_press=self.go_back
        )

        root.add_widget(self.back_btn)
        self.add_widget(root)

        self.log_system(
            "INFO",
            "AI screen initialized",
        )
        self.log_system(
            "STATUS",
            self.voice_status.text,
        )

    # -------------------------------------------------------------
    # Persistent visible conversation
    # -------------------------------------------------------------
    @staticmethod
    def default_conversation_text():
        return (
            "M12 AI:\n"
            "Hello, Anatoliy. How can I help?"
        )

    def load_conversation_history(self):
        """
        Load the complete visible conversation from disk.

        This archive is intentionally separate from AISessionMemory.
        AISessionMemory stays bounded for OpenAI prompt context, while this
        file preserves the full transcript that the user sees on screen.
        """
        try:
            if not AI_CONVERSATION_FILE.exists():
                return self.default_conversation_text()

            saved = AI_CONVERSATION_FILE.read_text(
                encoding="utf-8"
            ).strip()

            return (
                saved
                if saved
                else self.default_conversation_text()
            )

        except Exception as error:
            print(
                "AI conversation history load error: "
                f"{type(error).__name__}: {error}"
            )
            return self.default_conversation_text()

    def schedule_conversation_save(self, delay=0.15):
        """
        Debounce transcript writes while an AI answer is streaming.
        """
        if self._conversation_save_event is not None:
            self._conversation_save_event.cancel()

        self._conversation_save_event = Clock.schedule_once(
            self.save_conversation_history,
            delay,
        )

    def save_conversation_history(self, dt=0):
        """
        Save the complete visible conversation to disk.
        """
        self._conversation_save_event = None

        try:
            AI_CONVERSATION_FILE.parent.mkdir(
                parents=True,
                exist_ok=True,
            )

            temporary_file = AI_CONVERSATION_FILE.with_suffix(
                ".tmp"
            )

            temporary_file.write_text(
                self.chat_text.rstrip() + "\n",
                encoding="utf-8",
            )

            temporary_file.replace(
                AI_CONVERSATION_FILE
            )

        except Exception as error:
            print(
                "AI conversation history save error: "
                f"{type(error).__name__}: {error}"
            )

    def delete_conversation_history(self):
        """
        Remove the saved visible transcript.
        """
        if self._conversation_save_event is not None:
            self._conversation_save_event.cancel()
            self._conversation_save_event = None

        try:
            if AI_CONVERSATION_FILE.exists():
                AI_CONVERSATION_FILE.unlink()
        except Exception as error:
            print(
                "AI conversation history delete error: "
                f"{type(error).__name__}: {error}"
            )

    def render_chat_text(self):
        """Render text blocks and session-only uploaded-photo thumbnails."""
        self._render_android_chat_blocks()

    @staticmethod
    def _split_chat_blocks(text):
        """
        Split the saved transcript into small speaker/message blocks.

        A block begins at "You:" or "M12 AI:". Keeping blocks separate means
        Android never needs to render the entire transcript as one texture.
        """
        raw = str(text or "")

        if not raw:
            return [""]

        blocks = re.split(
            r"\n\n(?=(?:You|M12 AI):\n)",
            raw,
        )

        return [
            block
            for block in blocks
            if block != ""
        ]

    def _render_android_chat_blocks(self):
        """Reuse labels while streaming; add local thumbnails beside their upload."""
        if not hasattr(self, "chat_messages"):
            return
        blocks = self._split_chat_blocks(self.chat_text)
        labels = getattr(self, "_android_chat_labels", [])
        store = self._conversation_photos()
        revision = store.revision
        thumbnails = getattr(self, "_chat_photo_widgets", {})
        if len(labels) != len(blocks) or getattr(self, "_chat_photo_render_revision", -1) != revision:
            self.chat_messages.clear_widgets()
            for key in list(thumbnails):
                if store.get(key) is None:
                    widget = thumbnails.pop(key)
                    if hasattr(widget, "texture"):
                        widget.texture = None
                    widget._m12_core = None
            # Keep the existing labels on streaming updates and retained textures
            # on subsequent messages. No paths or image bytes enter chat_text.
            labels = []
            for index, block in enumerate(blocks):
                label = Label(
                    text=self.format_chat_links(block), markup=True,
                    font_size=ai_layout()["android_chat_font" if platform == "android" else "chat_font"],
                    size_hint_y=None, halign="left", valign="top",
                    color=(0.95, 0.95, 0.95, 1), padding=(height(6), height(6)),
                )
                label.bind(width=self._update_chat_label_width,
                           texture_size=self._update_chat_label_height,
                           on_ref_press=self.open_chat_url)
                labels.append(label)
                self.chat_messages.add_widget(label)
                payload = store.get(index)
                if payload is not None and block.startswith("You:\n[Photo attached]"):
                    if index not in thumbnails:
                        from services.conversation_photos import create_photo_thumbnail
                        try:
                            thumbnails[index] = create_photo_thumbnail(
                                payload, lambda *_args, key=index: self._open_conversation_photo(key),
                                height(115))
                        except Exception:
                            # Still offer a local open action if the preview could not decode.
                            button = Button(text="Open uploaded photo", size_hint_y=None, height=height(44))
                            button.bind(on_release=lambda *_args, key=index: self._open_conversation_photo(key))
                            thumbnails[index] = button
                    self.chat_messages.add_widget(thumbnails[index])
            self._android_chat_labels = labels
            self._chat_photo_widgets = thumbnails
            self._chat_photo_render_revision = revision
            return

        for label, block in zip(labels, blocks):
            rendered = self.format_chat_links(block)
            if label.text != rendered:
                label.text = rendered

    def _conversation_photos(self):
        from services.conversation_photos import ConversationPhotos
        store = getattr(self, "_conversation_photo_store", None)
        if store is None:
            store = ConversationPhotos()
            self._conversation_photo_store = store
        return store

    def _open_conversation_photo(self, index):
        """Display only the exact normalized JPEG retained for this chat block."""
        import io
        from kivy.core.image import Image as CoreImage
        payload = self._conversation_photos().get(index)
        if payload is None:
            return False
        try:
            for existing in list(getattr(self, "_chat_photo_popups", [])):
                existing.dismiss()
            thumb = getattr(self, "_chat_photo_widgets", {}).get(index)
            core = getattr(thumb, "_m12_core", None)
            if core is None:
                core = CoreImage(io.BytesIO(payload), ext="jpg", nocache=True)
            picture = Image(texture=core.texture, fit_mode="contain", nocache=True)
            content = BoxLayout(orientation="vertical", spacing=height(8), padding=height(8))
            content.add_widget(picture)
            close = Button(text="Close", size_hint_y=None, height=height(48), font_size=font(18))
            content.add_widget(close)
            popup = Popup(title="Uploaded Photo", content=content, size_hint=(0.95, 0.90))
            popups = getattr(self, "_chat_photo_popups", [])
            self._chat_photo_popups = popups
            popups.append(popup)
            def dismissed(*args):
                picture.texture = None
                if popup in popups:
                    popups.remove(popup)
            # Reuse the thumbnail texture and keep the underlying CoreImage alive
            # only until the popup closes.
            picture._m12_core = core
            def release(*args):
                picture._m12_core = None
                dismissed()
            popup.bind(on_dismiss=release)
            close.bind(on_release=lambda *_: popup.dismiss())
            popup.open()
            return True
        except Exception:
            self.show_voice_notice("Unable to display the uploaded photograph.")
            return False

    def _show_uploaded_photo_button(self, *args):
        answer = self._handle_local_photo_request("Show Uploaded Photo")
        if answer:
            self.voice_status.text = answer

    def _handle_local_photo_request(self, text):
        from services.conversation_photos import is_local_photo_request
        if not is_local_photo_request(text):
            return None
        russian = (getattr(self, "voice_language", "") == "ru" or
                   bool(re.search(r"[А-Яа-яЁё]", str(text))))
        index = self._conversation_photos().latest()
        if index is None:
            return ("В этой беседе нет загруженной фотографии." if russian else
                    "There is no uploaded photo in this conversation.")
        if not self._open_conversation_photo(index):
            return ("Не удалось показать загруженную фотографию." if russian else
                    "Unable to display the uploaded photograph.")
        return ("Вот загруженная фотография." if russian else
                "Here is the uploaded photograph.")

    def _clear_conversation_photos(self):
        for popup in list(getattr(self, "_chat_photo_popups", [])):
            popup.dismiss()
        for widget in getattr(self, "_chat_photo_widgets", {}).values():
            if hasattr(widget, "texture"):
                widget.texture = None
            widget._m12_core = None
        self._chat_photo_widgets = {}
        store = getattr(self, "_conversation_photo_store", None)
        if store is not None:
            store.clear()
        self._photo_chat_index = None

    # -------------------------------------------------------------
    # Clickable URLs in Conversation
    # -------------------------------------------------------------
    @staticmethod
    def format_chat_links(text):
        """Return safe Kivy markup with clickable http/https URLs."""
        raw_text = str(text or "")
        url_pattern = re.compile(r'https?://[^\s<>"]+')

        parts = []
        last_end = 0

        for match in url_pattern.finditer(raw_text):
            start, _ = match.span()
            original_url = match.group(0)
            url = original_url
            trailing = ""

            while url and url[-1] in ".,;:!?":
                trailing = url[-1] + trailing
                url = url[:-1]

            while url.endswith(")") and url.count("(") < url.count(")"):
                trailing = ")" + trailing
                url = url[:-1]

            parts.append(escape_markup(raw_text[last_end:start]))

            if url:
                safe_url = escape_markup(url)
                parts.append(
                    "[ref=" + safe_url + "]"
                    "[color=4da3ff][u]" + safe_url +
                    "[/u][/color][/ref]"
                )

            parts.append(escape_markup(trailing))
            last_end = match.end()

        parts.append(escape_markup(raw_text[last_end:]))
        return "".join(parts)

    def copy_gallery_image(
        self,
        item,
    ):
        """
        Copy the current image on desktop.

        Linux uses xclip when available.
        macOS uses osascript/NSPasteboard-compatible file copy behavior
        by copying the downloaded image file through the Finder clipboard.

        If binary image clipboard support is unavailable, the local file
        path is copied as text instead of failing silently.
        """
        if platform == "android":
            return

        if not isinstance(
            item,
            dict,
        ):
            return

        image_url = str(
            item.get(
                "original_url",
                "",
            )
            or item.get(
                "image_url",
                "",
            )
        ).strip()

        if not image_url:
            self.voice_status.text = (
                "Copy Image failed: no image URL"
            )
            return

        title = str(
            item.get(
                "title",
                "",
            )
            or self.current_image_query
            or "m12_image"
        ).strip()

        threading.Thread(
            target=self._copy_gallery_image_worker,
            args=(
                image_url,
                title,
            ),
            daemon=True,
        ).start()

        self.voice_status.text = (
            "Copying image..."
        )

    def _copy_gallery_image_worker(
        self,
        image_url,
        title,
    ):
        try:
            request = urllib.request.Request(
                image_url,
                headers={
                    "User-Agent": (
                        "M12OS/0.5.3 image clipboard"
                    ),
                },
            )

            ssl_context = ssl.create_default_context(
                cafile=certifi.where()
            )

            with urllib.request.urlopen(
                request,
                timeout=30,
                context=ssl_context,
            ) as response:
                image_bytes = response.read()
                content_type = str(
                    response.headers.get(
                        "Content-Type",
                        "",
                    )
                ).split(
                    ";",
                    1,
                )[0].strip().lower()

            filename = self._image_filename(
                title=title,
                image_url=image_url,
                content_type=content_type,
            )

            temp_dir = (
                Path.home()
                / ".cache"
                / "m12os"
                / "clipboard"
            )
            temp_dir.mkdir(
                parents=True,
                exist_ok=True,
            )

            temp_path = (
                temp_dir
                / filename
            )
            temp_path.write_bytes(
                image_bytes
            )

            copied = False

            if sys.platform.startswith(
                "linux"
            ):
                # Try xclip with MIME type first.
                mime = (
                    content_type
                    if content_type.startswith(
                        "image/"
                    )
                    else "image/png"
                )

                try:
                    process = subprocess.run(
                        [
                            "xclip",
                            "-selection",
                            "clipboard",
                            "-t",
                            mime,
                            "-i",
                            str(temp_path),
                        ],
                        check=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    copied = (
                        process.returncode == 0
                    )
                except Exception:
                    copied = False

            elif sys.platform == "darwin":
                # Copy the image file into the macOS clipboard via Finder.
                try:
                    script = (
                        'tell application "Finder" to set the clipboard '
                        f'to (POSIX file "{str(temp_path)}")'
                    )
                    process = subprocess.run(
                        [
                            "/usr/bin/osascript",
                            "-e",
                            script,
                        ],
                        check=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    copied = (
                        process.returncode == 0
                    )
                except Exception:
                    copied = False

            if not copied:
                # Safe fallback: copy file path as text.
                Clipboard.copy(
                    str(temp_path)
                )

            Clock.schedule_once(
                lambda dt, ok=copied, path=str(temp_path): (
                    self._finish_image_copy(
                        ok,
                        path,
                    )
                ),
                0,
            )

        except Exception as error:
            error_message = (
                f"{type(error).__name__}: "
                f"{error}"
            )

            Clock.schedule_once(
                lambda dt, message=error_message: (
                    self._finish_image_copy_error(
                        message
                    )
                ),
                0,
            )

    def _finish_image_copy(
        self,
        copied,
        path,
    ):
        self.voice_status.text = (
            "Image copied to clipboard"
            if copied
            else (
                "Image file path copied: "
                + str(path)
            )
        )

    def _finish_image_copy_error(
        self,
        error_message,
    ):
        self.voice_status.text = (
            "Copy Image failed: "
            + str(error_message)
        )

    def share_gallery_image(
        self,
        item,
    ):
        """
        Android: download the image to a temporary cache file and open
        the native share sheet using FileProvider.
        """
        if platform != "android":
            return

        if not isinstance(
            item,
            dict,
        ):
            return

        image_url = str(
            item.get(
                "original_url",
                "",
            )
            or item.get(
                "image_url",
                "",
            )
        ).strip()

        if not image_url:
            self.voice_status.text = (
                "Share Image failed: no image URL"
            )
            return

        title = str(
            item.get(
                "title",
                "",
            )
            or self.current_image_query
            or "m12_image"
        ).strip()

        threading.Thread(
            target=self._share_gallery_image_worker,
            args=(
                image_url,
                title,
            ),
            daemon=True,
        ).start()

        self.voice_status.text = (
            "Preparing image to share..."
        )

    def _share_gallery_image_worker(
        self,
        image_url,
        title,
    ):
        try:
            print(
                "[IMAGE DEBUG] Android share worker started",
                flush=True,
            )

            request = urllib.request.Request(
                image_url,
                headers={
                    "User-Agent": (
                        "M12OS/0.5.3 image share"
                    ),
                },
            )

            ssl_context = ssl.create_default_context(
                cafile=certifi.where()
            )

            with urllib.request.urlopen(
                request,
                timeout=30,
                context=ssl_context,
            ) as response:
                image_bytes = response.read()
                content_type = str(
                    response.headers.get(
                        "Content-Type",
                        "",
                    )
                ).split(
                    ";",
                    1,
                )[0].strip().lower()

            if not image_bytes:
                raise RuntimeError(
                    "Downloaded image is empty."
                )

            filename = self._image_filename(
                title=title,
                image_url=image_url,
                content_type=content_type,
            )

            (
                _destination,
                content_uri_string,
            ) = self._save_image_android_media_store(
                image_bytes=image_bytes,
                filename=filename,
                content_type=content_type,
            )

            print(
                "[IMAGE DEBUG] MediaStore share URI: "
                + content_uri_string,
                flush=True,
            )

            from jnius import autoclass, cast

            PythonActivity = autoclass(
                "org.kivy.android.PythonActivity"
            )
            Intent = autoclass(
                "android.content.Intent"
            )
            Uri = autoclass(
                "android.net.Uri"
            )

            activity = PythonActivity.mActivity
            content_uri = Uri.parse(
                content_uri_string
            )

            share_intent = Intent(
                Intent.ACTION_SEND
            )
            share_intent.setType(
                (
                    content_type
                    if content_type.startswith("image/")
                    else "image/*"
                )
            )
            share_intent.putExtra(
                Intent.EXTRA_STREAM,
                cast(
                    "android.os.Parcelable",
                    content_uri,
                ),
            )
            share_intent.addFlags(
                Intent.FLAG_GRANT_READ_URI_PERMISSION
            )

            JavaString = autoclass(
                "java.lang.String"
            )

            chooser = Intent.createChooser(
                share_intent,
                JavaString("Share Image"),
            )
            chooser.addFlags(
                Intent.FLAG_ACTIVITY_NEW_TASK
            )

            Clock.schedule_once(
                lambda dt, intent=chooser: (
                    self._launch_android_share_intent(
                        intent
                    )
                ),
                0,
            )

        except Exception as error:
            error_message = (
                f"{type(error).__name__}: {error}"
            )

            print(
                "[IMAGE DEBUG] SHARE ERROR: "
                + error_message,
                flush=True,
            )

            Clock.schedule_once(
                lambda dt, message=error_message: (
                    self._finish_image_share_error(
                        message
                    )
                ),
                0,
            )

    @staticmethod
    def _launch_android_share_intent(
        intent,
    ):
        from jnius import autoclass

        PythonActivity = autoclass(
            "org.kivy.android.PythonActivity"
        )

        PythonActivity.mActivity.startActivity(
            intent
        )

    def _finish_image_share_error(
        self,
        error_message,
    ):
        self.voice_status.text = (
            "Share Image failed: "
            + str(error_message)
        )

    def save_gallery_image(
        self,
        item,
    ):
        """
        Download and save one gallery image.

        Linux/macOS/desktop:
            ~/Pictures/M12 AI/

        Android:
            Saves through MediaStore into:
            Pictures/M12 AI/

        MediaStore avoids broad storage permissions on modern Android.
        """
        if not isinstance(
            item,
            dict,
        ):
            return

        image_url = str(
            item.get(
                "original_url",
                "",
            )
            or item.get(
                "image_url",
                "",
            )
        ).strip()

        if not image_url:
            self.voice_status.text = (
                "Image save failed: no image URL"
            )
            return

        title = str(
            item.get(
                "title",
                "",
            )
            or self.current_image_query
            or "m12_image"
        ).strip()

        threading.Thread(
            target=self._save_gallery_image_worker,
            args=(
                image_url,
                title,
            ),
            daemon=True,
        ).start()

        self.voice_status.text = (
            "Saving image..."
        )

    def _save_gallery_image_worker(
        self,
        image_url,
        title,
    ):
        try:
            print(
                "[IMAGE DEBUG] Android/desktop save worker started "
                f"platform={platform}",
                flush=True,
            )
            request = urllib.request.Request(
                image_url,
                headers={
                    "User-Agent": (
                        "M12OS/0.5.3 image downloader"
                    ),
                },
            )

            ssl_context = ssl.create_default_context(
                cafile=certifi.where()
            )

            with urllib.request.urlopen(
                request,
                timeout=30,
                context=ssl_context,
            ) as response:
                image_bytes = response.read()
                content_type = str(
                    response.headers.get(
                        "Content-Type",
                        "",
                    )
                ).split(
                    ";",
                    1,
                )[0].strip().lower()

            if not image_bytes:
                raise RuntimeError(
                    "Downloaded image is empty."
                )

            filename = self._image_filename(
                title=title,
                image_url=image_url,
                content_type=content_type,
            )

            if platform == "android":
                (
                    destination,
                    _content_uri,
                ) = self._save_image_android_media_store(
                    image_bytes=image_bytes,
                    filename=filename,
                    content_type=content_type,
                )
            else:
                destination = (
                    self._save_image_desktop(
                        image_bytes=image_bytes,
                        filename=filename,
                    )
                )

            Clock.schedule_once(
                lambda dt, path=destination: (
                    self._finish_image_save(
                        path
                    )
                ),
                0,
            )

        except Exception as error:
            error_message = (
                f"{type(error).__name__}: "
                f"{error}"
            )

            Clock.schedule_once(
                lambda dt, message=error_message: (
                    self._finish_image_save_error(
                        message
                    )
                ),
                0,
            )

    @staticmethod
    def _image_filename(
        title,
        image_url,
        content_type,
    ):
        """
        Build a safe file name while preserving a useful image extension.
        """
        value = str(
            title or "m12_image"
        )

        if value.lower().startswith(
            "file:"
        ):
            value = value[5:]

        value = re.sub(
            r"[^\w .()-]+",
            "_",
            value,
            flags=re.UNICODE,
        )

        value = re.sub(
            r"\s+",
            " ",
            value,
        ).strip(
            " ."
        )

        if not value:
            value = "m12_image"

        parsed_path = urllib.parse.urlparse(
            image_url
        ).path

        extension = Path(
            parsed_path
        ).suffix.lower()

        valid_extensions = {
            ".jpg",
            ".jpeg",
            ".png",
            ".webp",
            ".gif",
        }

        if extension not in valid_extensions:
            mime_extensions = {
                "image/jpeg": ".jpg",
                "image/png": ".png",
                "image/webp": ".webp",
                "image/gif": ".gif",
            }

            extension = mime_extensions.get(
                content_type,
                ".jpg",
            )

        if not value.lower().endswith(
            extension
        ):
            value += extension

        return value

    @staticmethod
    def _save_image_desktop(
        image_bytes,
        filename,
    ):
        pictures_dir = (
            Path.home()
            / "Pictures"
            / "M12 AI"
        )

        pictures_dir.mkdir(
            parents=True,
            exist_ok=True,
        )

        destination = (
            pictures_dir
            / filename
        )

        counter = 2

        while destination.exists():
            destination = (
                pictures_dir
                / (
                    f"{Path(filename).stem} "
                    f"({counter})"
                    f"{Path(filename).suffix}"
                )
            )
            counter += 1

        destination.write_bytes(
            image_bytes
        )

        return str(
            destination
        )

    @staticmethod
    def _save_image_android_media_store(
        image_bytes,
        filename,
        content_type,
    ):
        """
        Save through Android MediaStore into Pictures/M12 AI.

        Returns:
            (display_path, content_uri_string)
        """
        from jnius import autoclass

        PythonActivity = autoclass(
            "org.kivy.android.PythonActivity"
        )
        MediaColumns = autoclass(
            "android.provider.MediaStore$MediaColumns"
        )
        ImagesMedia = autoclass(
            "android.provider.MediaStore$Images$Media"
        )
        ContentValues = autoclass(
            "android.content.ContentValues"
        )
        Environment = autoclass(
            "android.os.Environment"
        )
        BuildVersion = autoclass(
            "android.os.Build$VERSION"
        )

        activity = PythonActivity.mActivity
        resolver = activity.getContentResolver()

        values = ContentValues()
        values.put(
            MediaColumns.DISPLAY_NAME,
            filename,
        )
        values.put(
            MediaColumns.MIME_TYPE,
            (
                content_type
                if str(content_type).startswith("image/")
                else "image/jpeg"
            ),
        )

        relative_path = (
            Environment.DIRECTORY_PICTURES
            + "/M12 AI"
        )

        if int(BuildVersion.SDK_INT) >= 29:
            values.put(
                MediaColumns.RELATIVE_PATH,
                relative_path,
            )

        collection = (
            ImagesMedia.EXTERNAL_CONTENT_URI
        )

        uri = resolver.insert(
            collection,
            values,
        )

        if uri is None:
            raise RuntimeError(
                "Android MediaStore could not create image."
            )

        output_stream = resolver.openOutputStream(
            uri
        )

        if output_stream is None:
            resolver.delete(
                uri,
                None,
                None,
            )
            raise RuntimeError(
                "Android MediaStore could not open image output."
            )

        try:
            output_stream.write(
                image_bytes
            )
            output_stream.flush()
        except Exception:
            try:
                resolver.delete(
                    uri,
                    None,
                    None,
                )
            except Exception:
                pass
            raise
        finally:
            output_stream.close()

        return (
            "Pictures/M12 AI/" + filename,
            str(uri.toString()),
        )

    def _finish_image_save(
        self,
        destination,
    ):
        self.voice_status.text = (
            "Image saved: "
            + str(destination)
        )

        self.log_system(
            "INFO",
            self.voice_status.text,
        )

    def _finish_image_save_error(
        self,
        error_message,
    ):
        print(
            "[IMAGE DEBUG] SAVE ERROR: "
            + str(error_message),
            flush=True,
        )

        self.voice_status.text = (
            "Image save failed: "
            + str(error_message)
        )

        self.log_system(
            "ERROR",
            self.voice_status.text,
        )

    def open_chat_url(
        self,
        instance,
        url,
    ):
        """
        Open a clicked Conversation URL in the system browser.
        """
        target = str(url or "").strip()

        if not target.startswith(
            ("http://", "https://")
        ):
            return

        try:
            if platform == "android":
                from jnius import autoclass

                Intent = autoclass(
                    "android.content.Intent"
                )
                Uri = autoclass(
                    "android.net.Uri"
                )
                PythonActivity = autoclass(
                    "org.kivy.android.PythonActivity"
                )

                intent = Intent(
                    Intent.ACTION_VIEW,
                    Uri.parse(target),
                )

                PythonActivity.mActivity.startActivity(
                    intent
                )

                self.voice_status.text = (
                    "Opening link in browser"
                )
                return

            opened = webbrowser.open(
                target,
                new=2,
            )

            self.voice_status.text = (
                "Opening link in browser"
                if opened
                else "Unable to open browser link"
            )

        except Exception as error:
            self.voice_status.text = (
                "Unable to open browser link: "
                f"{type(error).__name__}: {error}"
            )

    # -------------------------------------------------------------
    # ImageSkill popup gallery
    # -------------------------------------------------------------
    def handle_structured_skill_result(
        self,
    ):
        """
        Display structured ImageSkill results without changing the
        Conversation/System Log layout.
        """
        result = getattr(
            self.ai_router,
            "last_skill_result",
            None,
        )

        if result is None:
            return

        action = str(
            getattr(
                result,
                "action",
                "",
            )
        )

        if action not in {
            "show_image",
            "show_image_gallery",
        }:
            return

        data = getattr(
            result,
            "data",
            None,
        )

        if not isinstance(
            data,
            dict,
        ):
            return

        images = data.get(
            "images",
            [],
        )

        if not isinstance(
            images,
            list,
        ):
            images = []

        # Backward compatibility with ImageSkill v1.
        if not images:
            image_url = str(
                data.get(
                    "image_url",
                    "",
                )
            ).strip()

            if image_url:
                images = [
                    {
                        "image_url": image_url,
                        "source_url": str(
                            data.get(
                                "source_url",
                                "",
                            )
                        ).strip(),
                        "title": str(
                            data.get(
                                "title",
                                "",
                            )
                        ).strip(),
                    }
                ]

        images = [
            item
            for item in images[:4]
            if isinstance(
                item,
                dict,
            )
            and str(
                item.get(
                    "image_url",
                    "",
                )
            ).strip()
        ]

        if not images:
            return

        self.current_image_items = images
        self.current_image_query = str(
            data.get(
                "query",
                "",
            )
        ).strip()

        self.open_image_gallery_popup()

    def open_image_gallery_popup(
        self,
        instance=None,
    ):
        """
        Open up to four ImageSkill results in a separate 2x2 popup.
        """
        if not self.current_image_items:
            return

        content = BoxLayout(
            orientation="vertical",
            spacing=height(8),
            padding=height(8),
        )

        gallery = GridLayout(
            cols=2,
            spacing=height(8),
            size_hint=(1, 1),
        )

        popup = Popup(
            title=(
                self.current_image_query
                or "Images"
            ),
            title_size=font(22),
            content=content,
            size_hint=(0.95, 0.92),
        )

        for index, item in enumerate(
            self.current_image_items
        ):
            image_url = str(
                item.get(
                    "image_url",
                    "",
                )
            ).strip()

            if platform == "macosx":
                from utils.macos_image_search import create_mac_search_preview
                preview = create_mac_search_preview(item)
            else:
                preview = AsyncImage(
                    source=image_url,
                    allow_stretch=True,
                    keep_ratio=True,
                )

            preview._m12_image_index = index
            preview.bind(
                on_touch_down=lambda widget, touch, i=index: (
                    self.on_popup_gallery_image_touch(
                        widget,
                        touch,
                        i,
                        popup,
                    )
                )
            )

            gallery.add_widget(
                preview
            )

        close_btn = Button(
            text="Close",
            font_size=font(20),
            size_hint_y=None,
            height=height(48),
        )
        close_btn.bind(
            on_press=popup.dismiss
        )

        content.add_widget(
            gallery
        )
        content.add_widget(
            close_btn
        )

        popup.open()

    def on_popup_gallery_image_touch(
        self,
        instance,
        touch,
        index,
        gallery_popup,
    ):
        """
        Tap one gallery image to open it larger.
        """
        if not instance.collide_point(
            *touch.pos
        ):
            return False

        if getattr(
            touch,
            "is_mouse_scrolling",
            False,
        ):
            return False

        # Keep the gallery open underneath the large-image popup.
        # Closing the large image returns the user to the same gallery
        # so another picture can be selected.
        self.open_single_image_popup(
            index
        )
        return True

    def open_single_image_popup(
        self,
        index=0,
    ):
        """
        Open one selected gallery image at large size.
        """
        if not self.current_image_items:
            return

        index = max(
            0,
            min(
                int(index),
                len(
                    self.current_image_items
                ) - 1,
            ),
        )

        item = self.current_image_items[
            index
        ]

        image_url = str(
            item.get(
                "image_url",
                "",
            )
        ).strip()

        if not image_url:
            return

        title = str(
            item.get(
                "title",
                "",
            )
            or self.current_image_query
            or "Image"
        ).strip()

        content = BoxLayout(
            orientation="vertical",
            spacing=height(8),
            padding=height(8),
        )

        if platform == "macosx":
            from utils.macos_image_search import create_mac_search_preview
            large_image = create_mac_search_preview(item)
        else:
            large_image = AsyncImage(
                source=image_url,
                allow_stretch=True,
                keep_ratio=True,
            )

        buttons = BoxLayout(
            orientation="horizontal",
            size_hint_y=None,
            height=height(48),
            spacing=height(8),
        )

        share_copy_btn = Button(
            text=(
                "Share Image"
                if platform == "android"
                else "Copy Image"
            ),
            font_size=font(20),
        )

        save_btn = Button(
            text="Save Image",
            font_size=font(20),
        )

        source_btn = Button(
            text="Open Source",
            font_size=font(20),
        )

        close_btn = Button(
            text="Close",
            font_size=font(20),
        )

        buttons.add_widget(
            share_copy_btn
        )
        buttons.add_widget(
            save_btn
        )
        buttons.add_widget(
            source_btn
        )
        buttons.add_widget(
            close_btn
        )

        content.add_widget(
            large_image
        )
        content.add_widget(
            buttons
        )

        popup = Popup(
            title=title,
            title_size=font(22),
            content=content,
            size_hint=(0.96, 0.94),
        )

        source_url = str(
            item.get(
                "source_url",
                "",
            )
        ).strip()

        source_btn.disabled = (
            not bool(source_url)
        )

        def save_image(
            instance=None,
        ):
            print(
                "[IMAGE DEBUG] SAVE BUTTON PRESSED",
                flush=True,
            )

            self.save_gallery_image(
                item
            )

        def open_source(
            instance=None,
        ):
            if source_url:
                self.open_chat_url(
                    None,
                    source_url,
                )

        def share_or_copy(
            instance=None,
        ):
            print(
                "[IMAGE DEBUG] SHARE/COPY BUTTON PRESSED "
                f"platform={platform}",
                flush=True,
            )

            if platform == "android":
                self.share_gallery_image(
                    item
                )
            else:
                self.copy_gallery_image(
                    item
                )

        share_copy_btn.bind(
            on_press=share_or_copy
        )
        save_btn.bind(
            on_press=save_image
        )
        source_btn.bind(
            on_press=open_source
        )
        close_btn.bind(
            on_press=popup.dismiss
        )

        popup.open()

    # -------------------------------------------------------------
    # System Log
    # -------------------------------------------------------------
    def on_voice_status_changed(
        self,
        instance,
        value,
    ):
        text = str(value or "").strip()

        if not text or text == self._last_system_status:
            return

        self._last_system_status = text
        lower = text.lower()

        if any(
            word in lower
            for word in (
                "error",
                "failed",
                "exception",
                "certificate",
                "unable",
            )
        ):
            category = "ERROR"
        elif any(
            word in lower
            for word in (
                "listening",
                "voice",
                "speaking",
                "heard",
            )
        ):
            category = "VOICE"
        elif "connect" in lower or "realtime" in lower:
            category = "OPENAI"
        else:
            category = "STATUS"

        self.log_system(
            category,
            text,
        )

    def _update_chat_label_width(
        self,
        instance,
        width,
    ):
        usable_width = max(
            1,
            width - height(24),
        )

        instance.text_size = (
            usable_width,
            None,
        )

    def _update_chat_label_height(
        self,
        instance,
        texture_size,
    ):
        instance.height = max(
            texture_size[1] + height(24),
            height(40),
        )

    def _update_system_log_label_width(
        self,
        instance,
        width,
    ):
        if platform != "android":
            return

        usable_width = max(
            1,
            width - height(20),
        )

        instance.text_size = (
            usable_width,
            None,
        )

    def _update_system_log_label_height(
        self,
        instance,
        texture_size,
    ):
        if platform != "android":
            return

        instance.height = max(
            texture_size[1] + height(16),
            height(32),
        )

    def log_system(
        self,
        category,
        message,
    ):
        text = str(message or "").strip()

        if not text:
            return

        timestamp = datetime.now().strftime(
            "%H:%M:%S"
        )
        category_text = str(category or "INFO").upper()

        line = (
            f"{timestamp}  "
            f"{category_text:<7} "
            f"{text}"
        )

        self.system_log_lines.append(line)

        if len(self.system_log_lines) > self._system_log_limit:
            self.system_log_lines = self.system_log_lines[
                -self._system_log_limit:
            ]

        if not hasattr(self, "system_log_view"):
            return

        log_text = "\n".join(
            self.system_log_lines
        )

        self.system_log_view.text = log_text

        if self._log_auto_follow:
            Clock.schedule_once(
                self.scroll_system_log_to_bottom,
                0,
            )

    def scroll_system_log_to_bottom(
        self,
        dt=0,
    ):
        if not hasattr(self, "system_log_view"):
            return

        if not self._log_auto_follow:
            return

        if (
            platform == "android"
            and hasattr(
                self,
                "system_log_scroll",
            )
        ):
            self.system_log_scroll.scroll_y = 0
            return

        try:
            end_index = len(
                self.system_log_view.text
            )
            self.system_log_view.cursor = (
                self.system_log_view.get_cursor_from_index(
                    end_index
                )
            )

            ensure_visible = getattr(
                self.system_log_view,
                "_ensure_cursor_visible",
                None,
            )

            if callable(ensure_visible):
                ensure_visible()

        except Exception as error:
            print(
                "System Log auto-scroll error: "
                f"{type(error).__name__}: {error}"
            )

    def copy_system_log(
        self,
        instance=None,
    ):
        selected = ""

        if platform != "android":
            try:
                selected = str(
                    self.system_log_view.selection_text
                ).strip()
            except Exception:
                selected = ""

        text_to_copy = selected or "\n".join(
            self.system_log_lines
        )

        if not text_to_copy:
            self.voice_status.text = (
                "System Log is empty"
            )
            return

        copied = False
        copy_errors = []

        # First use Kivy's clipboard so Android, Linux, and macOS
        # applications can paste the text normally.
        try:
            Clipboard.copy(text_to_copy)
            copied = True
        except Exception as error:
            copy_errors.append(
                "Kivy clipboard: "
                f"{type(error).__name__}: {error}"
            )

        # On macOS also use pbcopy. This works even when Kivy is using
        # the deprecated pygame clipboard provider.
        if sys.platform == "darwin":
            try:
                process = subprocess.run(
                    ["/usr/bin/pbcopy"],
                    input=text_to_copy.encode("utf-8"),
                    check=True,
                )
                copied = copied or process.returncode == 0
            except Exception as error:
                copy_errors.append(
                    "pbcopy: "
                    f"{type(error).__name__}: {error}"
                )

        if copied:
            self.voice_status.text = (
                "Selected System Log text copied"
                if selected
                else "System Log copied"
            )
        else:
            self.voice_status.text = (
                "System Log copy failed: "
                + " | ".join(copy_errors)
            )

    def save_system_log(
        self,
        instance=None,
    ):
        log_text = "\n".join(
            self.system_log_lines
        ).strip()

        if not log_text:
            self.voice_status.text = (
                "System Log is empty"
            )
            return

        try:
            logs_dir = BASE_DIR / "logs"
            logs_dir.mkdir(
                parents=True,
                exist_ok=True,
            )

            filename = (
                "system_log_"
                + datetime.now().strftime(
                    "%Y-%m-%d_%H-%M-%S"
                )
                + ".txt"
            )
            destination = logs_dir / filename
            destination.write_text(
                log_text + "\n",
                encoding="utf-8",
            )

            self.voice_status.text = (
                f"System Log saved: {filename}"
            )

        except Exception as error:
            self.voice_status.text = (
                "System Log save failed: "
                f"{type(error).__name__}: {error}"
            )

    def clear_system_log(
        self,
        instance=None,
    ):
        self.system_log_lines = []
        self._last_system_status = ""

        if hasattr(self, "system_log_view"):
            self.system_log_view.text = ""

        self.log_system(
            "INFO",
            "System Log cleared",
        )

    # -------------------------------------------------------------
    # Screen lifecycle
    # -------------------------------------------------------------
    def on_pre_enter(self, *args):
        self.update_back_button()

        # Start navigation history with the screen from which
        # the global AI button was opened.
        if (
            not self.navigation_history
            or self.navigation_history[-1] != self.return_screen
        ):
            self.navigation_history = [self.return_screen]

        Clock.schedule_once(
            self.focus_message_input,
            0.15,
        )

    def focus_message_input(self, dt):
        if (
            not self.voice_is_busy
            and not self.ai_is_busy
            and self.manager
            and self.manager.current == self.name
        ):
            self.message_input.focus = True

    def on_leave(self, *args):
        self._cancel_linux_camera_capture()
        # Continuous voice intentionally keeps running while
        # Notes, Music, Calendar, and other screens are open.
        self.save_conversation_history()

    def update_back_button(self):
        screen_name = self.return_screen.replace(
            "_",
            " ",
        ).title()

        if not screen_name:
            screen_name = "Home"

        self.back_btn.text = (
            f"< Back to {screen_name}"
        )

    # -------------------------------------------------------------
    # AI / Control mode
    # -------------------------------------------------------------
    def toggle_mode(
        self,
        instance=None,
    ):
        """Switch between AI Mode and Control Mode."""
        self.set_mode(
            control_mode=not self.control_mode,
            announce=False,
        )

    def set_mode(
        self,
        control_mode,
        announce=True,
    ):
        """
        Set the active mode and synchronize both voice engines.
        """
        target_control = bool(
            control_mode
        )

        if target_control != self.control_mode and (
            self.realtime_voice_service is not None or self.continuous_voice
            or self.voice_is_busy or self.speech_is_busy
        ):
            self.stop_realtime_voice()

        if target_control:
            self._cancel_linux_camera_capture()
        self.control_mode = target_control
        self.continuous_voice = False

        if self.voice_service is not None:
            self.voice_service.stop_speaking()

        self.voice_btn.text = "Stop Voice" if (
            self.realtime_voice_active or self.realtime_voice_connecting
        ) else "Voice"
        self.update_mode_button()

        if not announce:
            return None

        if self.control_mode:
            return "Control Mode activated."

        return "AI Mode activated."

    @staticmethod
    def get_mode_command(
        message,
    ):
        """
        Return "ai", "control", or None for a reserved command.

        The check is intentionally broad because speech recognition may
        return phrases such as "open AI assistant" instead of "AI mode".
        """
        import re
        import unicodedata

        text = str(
            message
        ).strip().lower().replace(
            "’",
            "'",
        )

        text = unicodedata.normalize(
            "NFKD",
            text,
        )

        text = "".join(
            character
            for character in text
            if not unicodedata.combining(
                character
            )
        )

        text = re.sub(
            r"[^a-z0-9а-яё\s']+",
            " ",
            text,
        )

        text = " ".join(
            text.split()
        )

        ai_commands = {
            "ai mode",
            "mode ai",
            "switch to ai mode",
            "switch into ai mode",
            "change to ai mode",
            "go to ai mode",
            "talk to ai",
            "conversation mode",
            "assistant mode",
            "ai assistant",
            "open ai assistant",
            "switch to ai assistant",
            "go to ai assistant",
            "m12 ai",
            "open m12 ai",
        }

        control_commands = {
            "control mode",
            "mode control",
            "switch to control mode",
            "switch into control mode",
            "change to control mode",
            "go to control mode",
            "command mode",
            "application mode",
            "application control",
            "control applications",
            "app control mode",
        }

        if text in ai_commands:
            return "ai"

        if text in control_commands:
            return "control"

        # Accept harmless extra words added by speech recognition.
        if (
            "ai mode" in text
            or "ai assistant" in text
            or "m12 ai" in text
            or "conversation mode" in text
        ):
            return "ai"

        if (
            "control mode" in text
            or "command mode" in text
            or "application mode" in text
            or "application control" in text
        ):
            return "control"

        return None

    @staticmethod
    def load_voice_language():
        """
        Load the voice-recognition language saved by the AI screen.
        """
        if not AI_SETTINGS_FILE.exists():
            return "en"

        try:
            with AI_SETTINGS_FILE.open(
                "r",
                encoding="utf-8",
            ) as file:
                settings = json.load(file)

            if not isinstance(
                settings,
                dict,
            ):
                return "en"

            return VoiceService.normalize_language(
                settings.get(
                    "voice_language",
                    "en",
                )
            )

        except (
            OSError,
            json.JSONDecodeError,
        ) as error:
            print(
                "AI screen language load error: "
                f"{type(error).__name__}: {error}"
            )
            return "en"

    def cycle_voice_language(
        self,
        instance=None,
    ):
        """
        Cycle English -> Russian -> Auto.
        """
        codes = [
            code
            for code, _ in VOICE_LANGUAGES
        ]

        try:
            current_index = codes.index(
                self.voice_language
            )
        except ValueError:
            current_index = 0

        next_index = (
            current_index + 1
        ) % len(codes)

        self.set_voice_language(
            codes[next_index]
        )

    def set_voice_language(
        self,
        language,
    ):
        """
        Apply and persist the selected recognition language.
        """
        normalized = (
            VoiceService.normalize_language(
                language
            )
        )

        self.voice_language = normalized

        if self.voice_service is None:
            VoiceService.save_voice_language(
                normalized
            )
        else:
            self.voice_service.set_transcription_language(
                normalized,
                save=True,
            )

        if self.realtime_voice_service is not None:
            self.realtime_voice_service.set_language(
                normalized
            )

        self.update_language_button()

        language_name = dict(
            VOICE_LANGUAGES
        ).get(
            normalized,
            "Auto",
        )

        self.voice_status.text = (
            f"Voice language: {language_name}"
        )

    def update_language_button(
        self,
    ):
        language_name = dict(
            VOICE_LANGUAGES
        ).get(
            self.voice_language,
            "Auto",
        )

        self.language_btn.text = (
            f"Language: {language_name}"
        )

        colors = {
            "en": (
                0.18,
                0.42,
                0.65,
                1,
            ),
            "ru": (
                0.48,
                0.28,
                0.62,
                1,
            ),
            "auto": (
                0.32,
                0.42,
                0.42,
                1,
            ),
        }

        self.language_btn.background_color = (
            colors.get(
                self.voice_language,
                colors["auto"],
            )
        )

    def update_mode_button(
        self,
    ):
        """
        Update the one visible mode switch.
        """
        if self.control_mode:
            self.mode_btn.text = "Mode: Control"
            self.mode_btn.background_color = (
                0.72,
                0.34,
                0.16,
                1,
            )
            self.voice_status.text = "Control Mode"
            self.message_input.hint_text = (
                "Enter an M12 command..."
            )
        else:
            self.mode_btn.text = "Mode: AI"
            self.mode_btn.background_color = (
                0.20,
                0.48,
                0.76,
                1,
            )
            self.voice_status.text = "AI Mode"
            self.message_input.hint_text = (
                "Ask M12 AI anything..."
            )

        self._refresh_photo_controls()

    def get_system_status_text(self):
        if (
            self.manager
            and self.manager.has_screen("home")
        ):
            home = self.manager.get_screen("home")
            provider = getattr(
                home,
                "get_system_status_text",
                None,
            )

            if callable(provider):
                return provider()

        return "WiFi"


    def refresh_status_bar(self):
        if hasattr(self, "system_header"):
            self.system_header.refresh(0)

    def on_enter(
        self,
        *args,
    ):
        self.refresh_status_bar()
        """
        Opening the AI Assistant always activates AI Mode.

        This ensures an application command such as "Open AI Assistant"
        changes both the visible screen and the operating mode.
        """
        self.control_mode = False
        self.update_mode_button()

        self.render_chat_text()
        Clock.schedule_once(
            lambda dt: self.render_chat_text(),
            0,
        )
        Clock.schedule_once(
            self.scroll_to_bottom,
            0.05,
        )

        if self.realtime_voice_connecting:
            self.voice_btn.text = "Stop Voice"
        elif self.realtime_voice_active:
            self.voice_btn.text = "Stop Voice"
            self.voice_status.text = "Realtime connected — listening"
        elif not self.continuous_voice:
            self.voice_btn.text = "Voice"
            self.voice_status.text = "AI Mode"

    # -------------------------------------------------------------
    # Voice recognition
    # -------------------------------------------------------------
    def start_voice_input(self, instance=None):
        if getattr(self, "_voice_stopping", False):
            return
        # Stop is available during connection, recording, thinking and speech.
        if (self.realtime_voice_active or self.realtime_voice_connecting
                or self.realtime_typed_request_active or self.continuous_voice
                or self.voice_is_busy or self.speech_is_busy):
            # A physical button press gets a responsive modal wait screen.
            # Programmatic callers keep their synchronous shutdown contract.
            if instance is not None:
                self._request_user_voice_stop()
            else:
                self.stop_realtime_voice()
            return
        if self.control_mode:
            self.start_control_voice_input(instance)
        elif getattr(self, "_pending_photo", None) is not None and platform == "linux":
            self.send_attached_photo(by_voice=True)
        else:
            self.start_realtime_voice()

    def _schedule_voice_callback(self, callback, delay=0, generation=None):
        generation = self._voice_generation if generation is None else generation
        def guarded(dt):
            if generation == self._voice_generation:
                callback(dt)
        return Clock.schedule_once(guarded, delay)

    def _get_realtime_service(self):
        # Construct on Kivy's main thread so a worker cannot attach a new
        # service after Stop has retired the old one.
        if getattr(self, "_voice_stopping", False):
            raise RuntimeError("Voice is still stopping.")
        if self.realtime_voice_service is None:
            generation = self._voice_generation
            def guarded(callback):
                def dispatch(*args):
                    self._schedule_voice_callback(
                        lambda dt: callback(*args), generation=generation)
                return dispatch
            self.realtime_voice_service = RealtimeVoiceService(
                on_status=guarded(self._apply_realtime_status),
                on_user_transcript=guarded(self._apply_realtime_user_transcript),
                on_text_delta=guarded(self._apply_realtime_text_delta),
                on_text_done=guarded(self._apply_realtime_text_done),
                on_speech_started=guarded(lambda: setattr(
                    self.voice_status, "text", "Listening...")),
                on_speech_stopped=guarded(lambda: setattr(
                    self.voice_status, "text", "Thinking...")),
                on_local_request=lambda transcript: self.on_realtime_local_request(
                    transcript, generation=generation),
                on_local_answer=guarded(self._apply_realtime_local_answer),
                on_local_speech_done=guarded(self._finish_realtime_local_answer),
                on_error=guarded(self._finish_realtime_error),
            )
        return self.realtime_voice_service

    def start_realtime_voice(self):
        if getattr(self, "_voice_stopping", False):
            return
        if self.realtime_voice_active or self.realtime_voice_connecting:
            return
        self.realtime_voice_connecting = True
        self.voice_btn.text = "Stop Voice"
        self.voice_status.text = "Connecting Realtime voice..."
        self.set_controls_enabled(False)
        try:
            service = self._get_realtime_service()
            service.language = self.voice_language
        except Exception as error:
            self._finish_realtime_error(f"{type(error).__name__}: {error}")
            return
        threading.Thread(target=self._start_realtime_worker,
                         args=(service, self._voice_generation), daemon=True).start()

    def _start_realtime_worker(self, service, generation):
        try:
            if not service.start_conversation(timeout=20.0):
                return
            self._schedule_voice_callback(
                self._finish_realtime_started, generation=generation)
        except Exception as error:
            message = f"{type(error).__name__}: {error}"
            self._schedule_voice_callback(
                lambda dt: self._finish_realtime_error(message), generation=generation)

    def _finish_realtime_started(
        self,
        dt=0,
    ):
        self.realtime_voice_connecting = False
        self.realtime_voice_active = True
        self.continuous_voice = False
        self.voice_btn.text = "Stop Voice"
        self.voice_status.text = (
            "Realtime connected — listening"
        )
        self.set_controls_enabled(True)
        self.voice_btn.text = "Stop Voice"

    def _detach_voice_resources(self):
        """Main-thread state retirement; old queued callbacks cannot revive it."""
        self._voice_generation += 1
        self._photo_sending = False
        service, self.realtime_voice_service = self.realtime_voice_service, None
        local, self.voice_service = self.voice_service, None
        speech_queue, self.speech_queue = self.speech_queue, None

        self.realtime_voice_connecting = False
        self.realtime_voice_active = False
        self.realtime_answer_active = False
        self.realtime_answer_text = ""
        self.realtime_local_speech_active = False
        self.realtime_typed_request_active = False
        self.ai_is_busy = False
        self.voice_is_busy = False
        self.speech_is_busy = False
        self.continuous_voice = False
        if getattr(self, "setting_voice_text", False):
            self.setting_voice_text = False

        if speech_queue is not None:
            try:
                while True:
                    speech_queue.get_nowait()
            except queue.Empty:
                pass
            speech_queue.put_nowait(None)
        return service, local

    @staticmethod
    def _shutdown_voice_resources(resources):
        """Close audio and network resources without touching Kivy widgets."""
        service, local = resources
        errors = []
        if local is not None:
            try:
                local.cancel_pending()
            except Exception as error:
                errors.append(f"Local voice stop error: {error}")
        if service is not None:
            try:
                if not service.stop(permanent=True):
                    errors.append("Realtime connection is still closing")
            except Exception as error:
                errors.append(f"Realtime stop error: {error}")
        return errors

    def _finish_voice_shutdown(self, errors):
        self._hide_music_recording_popup()
        self._hide_web_search_popup()
        self.voice_btn.text = "Voice"
        self.voice_status.text = "; ".join(errors) if errors else "Voice stopped"
        self.set_controls_enabled(True)

    def stop_realtime_voice(self):
        """Synchronous shutdown for existing internal callers."""
        if getattr(self, "_voice_stopping", False):
            return
        resources = self._detach_voice_resources()
        self._finish_voice_shutdown(self._shutdown_voice_resources(resources))

    def _request_user_voice_stop(self):
        """Keep the UI responsive and reject repeat taps during Stop Voice."""
        if getattr(self, "_voice_stopping", False):
            return
        self._voice_stopping = True
        resources = self._detach_voice_resources()
        self._hide_music_recording_popup()
        self._hide_web_search_popup()
        self.voice_btn.text = "Stopping..."
        self.voice_status.text = "Stopping voice — please wait."
        self.set_controls_enabled(False)
        popup = None
        try:
            label = Label(text="Stopping voice — please wait…", font_size=font(18),
                          halign="center", valign="middle")
            label.bind(size=lambda widget, size: setattr(widget, "text_size", size))
            popup = Popup(title="Please wait", content=label, size_hint=(0.8, None),
                          height=height(140), auto_dismiss=False)
            popup.bind(on_dismiss=lambda *_: bool(self._voice_stopping))
            popup.open()
        except Exception:
            # The disabled button and shutdown gate still protect against
            # repeat taps if the platform cannot display a popup.
            popup = None
        self._voice_stop_popup = popup

        def finish(errors):
            self._voice_stopping = False
            wait_popup, self._voice_stop_popup = self._voice_stop_popup, None
            if wait_popup is not None:
                wait_popup.dismiss()
            self._finish_voice_shutdown(errors)

        def worker():
            errors = self._shutdown_voice_resources(resources)
            # Keep a brief protected interval for a rapid double tap; all
            # potentially slow audio/socket operations have already finished.
            Clock.schedule_once(lambda dt: finish(errors), 0.25)

        try:
            threading.Thread(target=worker, name="M12StopVoice", daemon=True).start()
        except RuntimeError:
            finish(self._shutdown_voice_resources(resources))

    def _finish_realtime_error(
        self,
        error_message,
    ):
        message = str(error_message)

        if "invalid_api_key" in message.lower() and platform == "linux":
            # Authentication failed before the request could be accepted.
            # Stop the session without deleting an unsent photo.
            self.stop_realtime_voice()
            notice = "OpenAI API key rejected. Save a valid key in Settings and retry."
            self.voice_status.text = notice
            self.show_voice_notice(notice, seconds=4)
            return

        # A local skill may finish before OpenAI starts a response.
        # In that case cancelling the nonexistent response is normal and
        # must not be shown as a Realtime failure.
        if "response_cancel_not_active" in message:
            self.realtime_answer_active = False
            self.realtime_answer_text = ""
            self.realtime_typed_request_active = False
            self.ai_is_busy = False

            if self.realtime_voice_active:
                self.voice_btn.text = "Stop Voice"
                self.voice_status.text = (
                    "Realtime connected — listening"
                )
            else:
                self.voice_btn.text = "Voice"
                self.voice_status.text = "Voice ready"

            self.set_controls_enabled(True)
            return

        if self.realtime_voice_active:
            self.realtime_typed_request_active = False
            self.ai_is_busy = False
            self.voice_status.text = f"Realtime error: {message}"
            self.set_controls_enabled(True)
            self.voice_btn.text = "Stop Voice"
            return
        self.stop_realtime_voice()
        self.realtime_voice_connecting = False
        self.realtime_typed_request_active = False
        self.ai_is_busy = False
        self.voice_btn.text = "Voice"
        self.voice_status.text = (
            f"Realtime error: {message}"
        )
        self.set_controls_enabled(True)

    def on_realtime_status(
        self,
        message,
    ):
        Clock.schedule_once(
            lambda dt: self._apply_realtime_status(
                message
            ),
            0,
        )

    def _apply_realtime_status(
        self,
        message,
    ):
        status_text = str(message or "").strip()

        normalized_status = status_text.lower()

        if normalized_status == "recording sample...":
            self._show_music_recording_popup()

        if normalized_status == "searching the web...":
            self._show_web_search_popup()
        elif (
            normalized_status.startswith("realtime answering")
            or normalized_status.startswith("realtime ready")
            or normalized_status.startswith("realtime error")
            or normalized_status.startswith("web search failed")
            or normalized_status.startswith("web search took too long")
        ):
            self._hide_web_search_popup()

        if self.realtime_voice_active:
            self.voice_status.text = status_text

    def _show_music_recording_popup(
        self,
    ):
        """Show a temporary recording meter while the 7-second sample records."""
        self._hide_music_recording_popup()

        content = BoxLayout(
            orientation="vertical",
            padding=height(18),
            spacing=height(10),
        )

        self._music_recording_meter_widget = _RecordingMeter(
            size_hint=(1, 0.62),
        )

        recording_label = Label(
            text="Recording Sample",
            font_size=font(20),
            bold=True,
            size_hint=(1, 0.38),
            halign="center",
            valign="middle",
        )
        recording_label.bind(
            size=lambda instance, value: setattr(
                instance,
                "text_size",
                value,
            )
        )

        content.add_widget(
            self._music_recording_meter_widget
        )
        content.add_widget(
            recording_label
        )

        # Draw the recording indicator directly on the AI screen. This avoids
        # Popup/ModalView theme images, which can appear as a missing-texture X
        # on some Kivy installations.
        content.size_hint = (0.42, 0.24)
        content.pos_hint = {
            "center_x": 0.5,
            "center_y": 0.56,
        }

        with content.canvas.before:
            panel_color = Color(
                0.06,
                0.08,
                0.12,
                0.96,
            )
            panel_rect = RoundedRectangle(
                pos=content.pos,
                size=content.size,
                radius=[height(18)],
            )

        content.bind(
            pos=lambda instance, value, rect=panel_rect: setattr(
                rect,
                "pos",
                value,
            ),
            size=lambda instance, value, rect=panel_rect: setattr(
                rect,
                "size",
                value,
            ),
        )

        content._m12_recording_panel_color = panel_color
        content._m12_recording_panel_rect = panel_rect

        self._music_recording_popup = content
        self.add_widget(content)

        self._music_recording_meter_event = (
            Clock.schedule_interval(
                self._advance_music_recording_meter,
                1.0 / 60.0,
            )
        )

        # RealtimeVoiceService owns the actual 7-second capture. Keep this
        # popup independent from later status messages so it cannot disappear
        # early when the normal listening status is emitted during capture.
        self._music_recording_close_event = (
            Clock.schedule_once(
                self._hide_music_recording_popup,
                7.0,
            )
        )

    def _advance_music_recording_meter(
        self,
        dt=0,
    ):
        spinner = self._music_recording_meter_widget

        if spinner is None:
            return False

        spinner.advance()
        return True

    def _hide_music_recording_popup(
        self,
        dt=0,
    ):
        spinner_event = self._music_recording_meter_event
        self._music_recording_meter_event = None

        if spinner_event is not None:
            try:
                spinner_event.cancel()
            except Exception:
                pass

        close_event = self._music_recording_close_event
        self._music_recording_close_event = None

        if close_event is not None:
            try:
                close_event.cancel()
            except Exception:
                pass

        panel = self._music_recording_popup
        self._music_recording_popup = None
        self._music_recording_meter_widget = None

        if panel is not None:
            try:
                if panel.parent is self:
                    self.remove_widget(panel)
            except Exception:
                pass

        return False

    def _show_web_search_popup(
        self,
    ):
        """Show the existing M12 12-dot activity meter while web search runs."""
        self._hide_web_search_popup()

        content = BoxLayout(
            orientation="vertical",
            padding=height(18),
            spacing=height(10),
        )

        self._web_search_meter_widget = _RecordingMeter(
            size_hint=(1, 0.62),
        )

        searching_label = Label(
            text="Searching the web",
            font_size=font(20),
            bold=True,
            size_hint=(1, 0.38),
            halign="center",
            valign="middle",
        )
        searching_label.bind(
            size=lambda instance, value: setattr(
                instance,
                "text_size",
                value,
            )
        )

        content.add_widget(
            self._web_search_meter_widget
        )
        content.add_widget(
            searching_label
        )

        # Match the Music Recognition activity panel style.
        content.size_hint = (0.42, 0.24)
        content.pos_hint = {
            "center_x": 0.5,
            "center_y": 0.56,
        }

        with content.canvas.before:
            panel_color = Color(
                0.06,
                0.08,
                0.12,
                0.96,
            )
            panel_rect = RoundedRectangle(
                pos=content.pos,
                size=content.size,
                radius=[height(18)],
            )

        content.bind(
            pos=lambda instance, value, rect=panel_rect: setattr(
                rect,
                "pos",
                value,
            ),
            size=lambda instance, value, rect=panel_rect: setattr(
                rect,
                "size",
                value,
            ),
        )

        content._m12_web_search_panel_color = panel_color
        content._m12_web_search_panel_rect = panel_rect

        self._web_search_popup = content
        self.add_widget(content)

        self._web_search_meter_event = (
            Clock.schedule_interval(
                self._advance_web_search_meter,
                1.0 / 60.0,
            )
        )

    def _advance_web_search_meter(
        self,
        dt=0,
    ):
        meter = self._web_search_meter_widget

        if meter is None:
            return False

        meter.advance()
        return True

    def _hide_web_search_popup(
        self,
        dt=0,
    ):
        meter_event = self._web_search_meter_event
        self._web_search_meter_event = None

        if meter_event is not None:
            try:
                meter_event.cancel()
            except Exception:
                pass

        panel = self._web_search_popup
        self._web_search_popup = None
        self._web_search_meter_widget = None

        if panel is not None:
            try:
                if panel.parent is self:
                    self.remove_widget(panel)
            except Exception:
                pass

        return False

    def on_realtime_user_transcript(
        self,
        transcript,
    ):
        Clock.schedule_once(
            lambda dt: self._apply_realtime_user_transcript(
                transcript
            ),
            0,
        )

    def _apply_realtime_user_transcript(
        self,
        transcript,
    ):
        text = str(
            transcript
        ).strip()

        if not text:
            return

        if AIActions.is_stop_voice_command(text):
            self.stop_realtime_voice()
            return

        # While a local skill answer is being spoken, the always-on
        # Realtime microphone may hear M12's own speaker output. Ignore
        # those echo transcripts, but still allow a real Stop/Стоп command.
        if self.realtime_local_speech_active:
            if self.is_local_speech_stop_command(text):
                self.stop_realtime_local_speech()
            return

        mode_command = self.get_mode_command(
            text
        )

        if mode_command == "control":
            service = self.realtime_voice_service

            if service is not None:
                service.cancel_response()

            self.append_message(
                speaker="You",
                message=text,
            )

            self.stop_realtime_voice()

            answer = self.set_mode(
                control_mode=True,
                announce=True,
            )

            self.append_message(
                speaker="M12 AI",
                message=answer,
            )

            self.voice_status.text = answer

            # Continue hands-free in Control Mode.
            self.continuous_voice = True
            self.voice_btn.text = "Stop Voice"
            self.voice_btn.disabled = False
            self._schedule_voice_callback(self.begin_voice_cycle, 0.7)
            return

        self.append_message(
            speaker="You",
            message=text,
        )

        self.session_memory.add_user(
            text,
            route="normal",
        )

        try:
            self.ai_router.capture_automatic_fact(
                text
            )
        except Exception as error:
            print(
                "Permanent-memory capture error: "
                f"{type(error).__name__}: {error}"
            )

    @staticmethod
    def is_local_speech_stop_command(
        message,
    ):
        """Return True for a command that interrupts local-skill speech."""
        text = str(message).strip().lower().replace("’", "'")
        text = re.sub(r"[^a-z0-9а-яё'\s]+", " ", text)
        text = " ".join(text.split())

        stop_commands = {
            "stop",
            "stop please",
            "please stop",
            "pause",
            "quiet",
            "be quiet",
            "stop talking",
            "stop speaking",
            "стоп",
            "остановись",
            "останови",
            "хватит",
            "замолчи",
            "перестань",
            "перестань говорить",
        }

        return text in stop_commands

    def stop_realtime_local_speech(
        self,
        dt=0,
    ):
        """Immediately stop a local-skill spoken answer and keep listening."""
        self.realtime_local_speech_active = False

        if self.voice_service is not None:
            try:
                self.voice_service.stop_speaking()
            except Exception as error:
                print(
                    "Local-speech stop error: "
                    f"{type(error).__name__}: {error}"
                )

        service = self.realtime_voice_service

        if service is not None:
            try:
                service.resume_microphone_after_local_answer()
            except Exception as error:
                print(
                    "Realtime microphone resume error: "
                    f"{type(error).__name__}: {error}"
                )

        if self.realtime_voice_active:
            self.voice_status.text = (
                "Realtime connected — listening"
            )

    def on_realtime_local_request(
        self,
        transcript,
        generation=None,
    ):
        """Run local skills on Kivy's main thread and return their result."""
        generation = self._voice_generation if generation is None else generation
        if generation != self._voice_generation:
            return True, ""
        text = str(transcript).strip()

        if not text:
            return False, ""

        if self.realtime_local_speech_active:
            if self.is_local_speech_stop_command(text):
                self._schedule_voice_callback(self.stop_realtime_local_speech, generation=generation)

            # Swallow everything heard while local TTS is active. Most of
            # it is the device hearing its own speaker. Returning handled
            # prevents OpenAI Realtime from creating a second response.
            return True, ""

        completed = threading.Event()
        result_holder = {
            "handled": False,
            "answer": "",
        }

        def run_local_router(dt):
            try:
                if generation != self._voice_generation:
                    return
                local_photo_answer = self._handle_local_photo_request(text)
                if local_photo_answer is not None:
                    result_holder["handled"] = True
                    result_holder["answer"] = local_photo_answer
                    return
                handled, answer = (
                    self.ai_router.process_local(
                        message=text,
                        ai_screen=self,
                    )
                )

                result_holder["handled"] = bool(
                    handled
                )
                result_holder["answer"] = str(
                    answer or ""
                ).strip()

                if result_holder["handled"]:
                    self.handle_structured_skill_result()

            except Exception as error:
                print(
                    "Realtime local routing error: "
                    f"{type(error).__name__}: {error}"
                )

            finally:
                completed.set()

        Clock.schedule_once(
            run_local_router,
            0,
        )

        # Do not block socket shutdown waiting on a UI callback after Stop.
        for _ in range(100):
            if generation != self._voice_generation:
                return True, ""
            if completed.wait(timeout=0.05):
                break
        else:
            print("Realtime local routing timed out.")
            return False, ""

        return (
            result_holder["handled"],
            result_holder["answer"],
        )

    def on_realtime_local_answer(
        self,
        answer,
    ):
        Clock.schedule_once(
            lambda dt: self._apply_realtime_local_answer(
                answer
            ),
            0,
        )

    def _apply_realtime_local_answer(
        self,
        answer,
    ):
        text = str(answer or "").strip()

        if not text:
            return

        # Cancel any Realtime assistant response that may have started for
        # this turn. A handled local skill must be the only speaking path.
        service = self.realtime_voice_service

        if service is not None:
            try:
                service.cancel_response()
            except Exception as error:
                print(
                    "Realtime cancel before local answer error: "
                    f"{type(error).__name__}: {error}"
                )

        # Keep the Realtime microphone active while a local answer is
        # spoken so Stop/Стоп can interrupt it. Echo transcripts are
        # suppressed by the guards above.
        self.realtime_local_speech_active = True

        self.append_message(
            speaker="M12 AI",
            message=text,
        )

        self.session_memory.add_assistant(
            text,
            route="local",
        )

        self.voice_status.text = (
            "Answering with local skill..."
        )

        threading.Thread(
            target=self._speak_realtime_local_answer,
            args=(text, service, self._voice_generation),
            daemon=True,
        ).start()

    def _speak_realtime_local_answer(self, answer, service, generation):
        try:
            if service is not None:
                service.speak_local_answer(answer)
            return
        except Exception as error:
            message = f"{type(error).__name__}: {error}"
            self._schedule_voice_callback(
                lambda dt: self._finish_realtime_local_answer(message),
                generation=generation)

    def on_realtime_local_speech_done(
        self,
    ):
        Clock.schedule_once(
            lambda dt: self._finish_realtime_local_answer(
                ""
            ),
            0,
        )

    def _finish_realtime_local_answer(
        self,
        error_message="",
    ):
        self.realtime_local_speech_active = False
        if error_message:
            self.voice_status.text = (
                "Local answer speech failed"
            )
        elif self.realtime_voice_active:
            self.voice_status.text = (
                "Realtime connected — listening"
            )

    def on_realtime_text_delta(
        self,
        delta,
    ):
        Clock.schedule_once(
            lambda dt: self._apply_realtime_text_delta(
                delta
            ),
            0,
        )

    def _apply_realtime_text_delta(
        self,
        delta,
    ):
        if not self.realtime_answer_active:
            self.realtime_answer_active = True
            self.realtime_answer_text = ""
            self.append_message(
                speaker="M12 AI",
                message="",
            )

        self.realtime_answer_text += str(
            delta
        )

        self.replace_last_ai_message(
            self.realtime_answer_text
        )

    def on_realtime_text_done(
        self,
        text,
    ):
        Clock.schedule_once(
            lambda dt: self._apply_realtime_text_done(
                text
            ),
            0,
        )

    def _apply_realtime_text_done(
        self,
        text,
    ):
        answer = str(
            text
        ).strip()

        if answer:
            if not self.realtime_answer_active:
                self.append_message(
                    speaker="M12 AI",
                    message=answer,
                )
            elif answer != self.realtime_answer_text.strip():
                self.realtime_answer_text = answer
                self.replace_last_ai_message(
                    answer
                )

            self.session_memory.add_assistant(
                answer,
                route="normal",
            )

        self.realtime_answer_active = False
        self.realtime_answer_text = ""

        if self.realtime_typed_request_active:
            self.realtime_typed_request_active = False
            self.ai_is_busy = False
            self.set_controls_enabled(True)

        if self.realtime_voice_active:
            self.voice_btn.text = "Stop Voice"
            self.voice_status.text = (
                "Realtime connected — listening"
            )
        else:
            self.voice_btn.text = "Voice"
            self.voice_status.text = "AI Mode"

    def on_realtime_speech_started(
        self,
    ):
        Clock.schedule_once(
            lambda dt: setattr(
                self.voice_status,
                "text",
                "Listening...",
            ),
            0,
        )

    def on_realtime_speech_stopped(
        self,
    ):
        Clock.schedule_once(
            lambda dt: setattr(
                self.voice_status,
                "text",
                "Thinking...",
            ),
            0,
        )

    def on_realtime_error(
        self,
        message,
    ):
        Clock.schedule_once(
            lambda dt: self._finish_realtime_error(
                str(message)
            ),
            0,
        )

    def start_control_voice_input(self, instance=None):
        if getattr(self, "_voice_stopping", False):
            return
        if self.continuous_voice or self.voice_is_busy or self.speech_is_busy:
            self.stop_realtime_voice()
            return
        if self.ai_is_busy:
            return
        self.continuous_voice = True
        self.begin_voice_cycle()

    def begin_voice_cycle(self, dt=0):
        if not self.continuous_voice:
            return

        if (
            self.voice_is_busy
            or self.ai_is_busy
            or self.speech_is_busy
        ):
            return

        self.voice_is_busy = True
        self.set_controls_enabled(False)

        self.voice_btn.text = "Stop Voice"
        self.voice_status.text = (
            "Speak now — recording for 6 seconds"
        )

        self.message_input.focus = False

        try:
            if self.voice_service is None:
                self.voice_service = VoiceService()
                self.voice_service.set_transcription_language(self.voice_language, save=False)
        except Exception as error:
            self.voice_error(f"{type(error).__name__}: {error}")
            return

        threading.Thread(
            target=self.record_voice_worker,
            args=(self.voice_service, self._voice_generation),
            daemon=True,
        ).start()

    def record_voice_worker(self, service, generation):
        try:
            recognized_text = service.record_and_transcribe(duration=6)
            self._schedule_voice_callback(
                lambda dt: self.voice_success(recognized_text), generation=generation)
        except Exception as error:
            error_message = f"{type(error).__name__}: {error}"
            self._schedule_voice_callback(
                lambda dt: self.voice_error(error_message), generation=generation)

    def voice_success(
        self,
        recognized_text,
    ):
        recognized_text = str(
            recognized_text
        ).strip()

        self.voice_is_busy = False
        self.voice_btn.text = "Stop Voice" if self.continuous_voice else "Voice"

        if not recognized_text:
            self.voice_status.text = (
                "No speech was recognized"
            )
            self.set_controls_enabled(True)
            return

        self.voice_status.text = (
            f'Heard: "{recognized_text}"'
        )

        # Show recognized speech without switching out of
        # continuous voice mode.
        self.setting_voice_text = True
        self.message_input.text = recognized_text
        self.setting_voice_text = False

        # Automatically submit the voice command.
        self._schedule_voice_callback(
            lambda dt: self.send_voice_message(
                recognized_text
            ),
            0.20,
        )

    def handle_global_mode_command(
        self,
        message,
        source="typed",
    ):
        """
        Handle mode commands before AI, plugins, or busy checks.
        """
        mode_command = self.get_mode_command(
            message
        )

        if mode_command is None:
            return False

        self.append_message(
            speaker="You",
            message=str(message).strip(),
        )

        if mode_command == "control":
            if self.realtime_voice_active:
                self.stop_realtime_voice()

            answer = self.set_mode(
                control_mode=True,
                announce=True,
            )

            self.append_message(
                speaker="M12 AI",
                message=answer,
            )

            if source == "voice":
                self.continuous_voice = True
                self.voice_btn.text = "Stop Voice"
                self.voice_btn.disabled = False
                self._schedule_voice_callback(self.begin_voice_cycle, 0.7)

        else:
            answer = self.set_mode(
                control_mode=False,
                announce=True,
            )

            self.append_message(
                speaker="M12 AI",
                message=answer,
            )

            if source == "voice":
                self.start_realtime_voice()

        self.voice_status.text = answer
        return True

    def send_voice_message(
        self,
        recognized_text,
    ):
        if not self.continuous_voice:
            return
        if AIActions.is_stop_voice_command(recognized_text):
            AIActions.stop_listening_and_go_back(self)
            return
        # Global mode commands must work even while AI is busy.
        if self.handle_global_mode_command(
            recognized_text,
            source="voice",
        ):
            self.message_input.text = ""
            return

        if self.ai_is_busy:
            return

        self.message_input.text = ""

        self.process_message(
            user_message=recognized_text,
            source="voice",
        )

    def voice_error(
        self,
        error_message,
    ):
        self.voice_is_busy = False
        self.set_controls_enabled(True)

        error_text = str(error_message)
        error_lower = error_text.lower()

        # Silence is normal in continuous conversation mode.
        # Do not stop Voice; tell the user and listen again.
        silence_error = (
            "recording was silent" in error_lower
            or "no speech was recognized" in error_lower
            or "speak louder" in error_lower
        )

        if silence_error and self.continuous_voice:
            self.voice_btn.text = "Stop Voice"
            self.voice_status.text = (
                "I didn't hear you. Please speak again."
            )

            # Do not add silence notices to the chat history.
            # This lets the user keep reading a scrolled-up answer
            # without the conversation jumping back to the bottom.
            self._schedule_voice_callback(
                self.begin_voice_cycle,
                1.2,
            )
            return

        # A real microphone, network, or transcription error
        # stops continuous mode.
        self.continuous_voice = False
        self.voice_btn.text = "Voice"
        self.voice_status.text = (
            "Voice recognition failed"
        )

        self.append_message(
            speaker="M12 AI",
            message=(
                "Voice error:\n"
                f"{error_text}"
            ),
        )

    # -------------------------------------------------------------
    # Chat sizing
    # -------------------------------------------------------------
    def update_chat_text_size(
        self,
        instance,
        width,
    ):
        return None

    def update_chat_height(
        self,
        instance,
        texture_size,
    ):
        return None

    # -------------------------------------------------------------
    # Typing mode
    # -------------------------------------------------------------
    def on_message_text_changed(
        self,
        instance,
        value,
    ):
        """
        Stop continuous listening when the user begins typing.

        Text inserted by voice recognition is ignored so voice
        conversation mode can continue normally.
        """
        if self.setting_voice_text:
            return

        typed_text = str(value).strip()

        if (
            typed_text
            and self.continuous_voice
            and not self.voice_is_busy
        ):
            self.continuous_voice = False
            self.voice_btn.text = "Voice"
            self.voice_status.text = "Typing mode"

            # A previously scheduled voice cycle may still run,
            # but begin_voice_cycle() will now exit immediately
            # because continuous_voice is False.

    # -------------------------------------------------------------
    # Typed message
    # -------------------------------------------------------------
    def _photo_input_blocked(self):
        return bool(
            self.control_mode or getattr(self, "_voice_stopping", False)
            or getattr(self, "_photo_selecting", False)
            or getattr(self, "_photo_sending", False)
            or self.realtime_voice_connecting or self.realtime_typed_request_active
            or self.ai_is_busy or self.voice_is_busy or self.speech_is_busy
            or self.realtime_answer_active
        )

    def _refresh_photo_controls(self):
        # Also usable by the headless Stop Voice tests, which do not build UI.
        if not hasattr(self, "camera_btn"):
            return
        blocked = self._photo_input_blocked()
        self.camera_btn.disabled = blocked
        self.gallery_btn.disabled = blocked
        if hasattr(self, "uploaded_photo_btn"):
            self.uploaded_photo_btn.disabled = self._conversation_photos().latest() is None
        photo = self._pending_photo
        self.photo_panel.height = height(82) if photo else 0
        self.photo_panel.opacity = 1 if photo else 0
        self.photo_panel.disabled = photo is None
        self.photo_voice_btn.disabled = blocked or photo is None
        self.photo_remove_btn.disabled = self._photo_sending or self._photo_selecting
        self.photo_preview.source = str(photo.path) if photo else ""
        if photo:
            self.photo_label.text = (
                "Camera preview only" if photo.preview_only else "Photo attached"
            )
            if self.control_mode:
                self.photo_label.text = "Switch to AI Mode"

    def open_photo_picker(self, kind):
        if self._photo_input_blocked():
            return
        # Do not continue listening while the user is in a camera/gallery app.
        # A subsequent typed send remains microphone-off; Ask by Voice is explicit.
        if self.realtime_voice_service is not None or self.continuous_voice:
            self.stop_realtime_voice()
        self._photo_selecting = True
        self._refresh_photo_controls()
        self.voice_btn.disabled = True
        self.send_btn.disabled = True
        try:
            if platform == "android":
                self._photo_picker = AndroidPhotoPicker(
                    lambda photo, error: Clock.schedule_once(
                        lambda dt: self._finish_photo_selection(photo, error), 0))
                self._photo_picker.open(kind)
            elif kind == "gallery":
                self._open_desktop_gallery()
            else:
                self._open_desktop_camera()
        except Exception:
            self._finish_photo_selection(None, "Unable to open the selected photo source.")

    def _open_desktop_gallery(self):
        """Desktop thumbnail gallery; thumbnails stay local and are decoded off the UI thread."""
        import io
        from kivy.core.image import Image as CoreImage

        PAGE_SIZE = 36
        home = Path.home()
        initial = home / "Pictures" if (home / "Pictures").is_dir() else home
        layout = BoxLayout(orientation="vertical", padding=height(10), spacing=height(8))
        nav = BoxLayout(size_hint_y=None, height=height(46), spacing=height(6))
        up = Button(text="Up", size_hint_x=None, width=height(54), font_size=font(15))
        home_button = Button(text="Home", size_hint_x=None, width=height(72), font_size=font(15))
        path_input = TextInput(text=str(initial), multiline=False, font_size=font(15),
                               padding=(height(6), height(6)))
        go = Button(text="Go", size_hint_x=None, width=height(54), font_size=font(15))
        for widget in (up, home_button, path_input, go):
            nav.add_widget(widget)
        layout.add_widget(nav)

        scroll = ScrollView(do_scroll_x=False, bar_width=height(8))
        grid = GridLayout(cols=4, size_hint_y=None, spacing=height(8),
                          row_force_default=True, row_default_height=height(138))
        grid.bind(minimum_height=grid.setter("height"))
        grid.bind(width=lambda widget, width: setattr(
            widget, "cols", max(2, min(7, int(width / max(1, height(152)))))))
        scroll.add_widget(grid)
        layout.add_widget(scroll)

        page_row = BoxLayout(size_hint_y=None, height=height(36), spacing=height(6))
        prev = Button(text="Previous", size_hint_x=0.24, font_size=font(14))
        counter = Label(text="", font_size=font(14))
        next_page = Button(text="Next", size_hint_x=0.24, font_size=font(14))
        for widget in (prev, counter, next_page):
            page_row.add_widget(widget)
        layout.add_widget(page_row)
        status = Label(text="Choose a picture", size_hint_y=None, height=height(30),
                       font_size=font(15), shorten=True, shorten_from="right")
        status.bind(size=lambda widget, size: setattr(widget, "text_size", size))
        layout.add_widget(status)
        actions = BoxLayout(size_hint_y=None, height=height(52), spacing=height(6))
        attach = Button(text="Attach", disabled=True, font_size=font(17),
                        background_normal="", background_color=(0.1, 0.4, 0.3, 1))
        cancel = Button(text="Cancel", font_size=font(17))
        actions.add_widget(attach)
        actions.add_widget(cancel)
        layout.add_widget(actions)
        popup = Popup(title="Gallery", content=layout, size_hint=(0.92, 0.90), auto_dismiss=False)

        closed = threading.Event()
        jobs = queue.Queue(maxsize=1)
        state = {"directory": initial, "entries": [], "page": 0, "selected": None,
                 "button": None, "token": None, "attaching": False}

        def display_thumbnail(token, widget, jpeg):
            if closed.is_set() or state["token"] is not token or token.is_set():
                return
            if jpeg:
                try:
                    widget.texture = CoreImage(io.BytesIO(jpeg), ext="jpg", nocache=True).texture
                except Exception:
                    pass

        def thumbnail_worker():
            while not closed.is_set():
                try:
                    token, tasks = jobs.get(timeout=0.2)
                except queue.Empty:
                    continue
                for source, widget in tasks:
                    if closed.is_set() or token.is_set():
                        break
                    try:
                        jpeg = prepare_gallery_thumbnail(source)
                    except Exception:
                        jpeg = None
                    if closed.is_set() or token.is_set():
                        break
                    Clock.schedule_once(lambda dt, t=token, w=widget, data=jpeg:
                                        display_thumbnail(t, w, data), 0)

        def select_image(source, button):
            old = state["button"]
            if old is not None:
                old.background_color = (0.20, 0.23, 0.30, 1)
            button.background_color = (0.15, 0.46, 0.38, 1)
            state["selected"], state["button"] = source, button
            status.text = source.name
            attach.disabled = False

        def show_page(page):
            if closed.is_set():
                return
            if state["token"] is not None:
                state["token"].set()
            token = threading.Event()
            state["token"] = token
            state["selected"] = state["button"] = None
            attach.disabled = True
            entries = state["entries"]
            pages = max(1, (len(entries) + PAGE_SIZE - 1) // PAGE_SIZE)
            state["page"] = max(0, min(page, pages - 1))
            prev.disabled = state["page"] <= 0
            next_page.disabled = state["page"] >= pages - 1
            counter.text = f"{state['page'] + 1} / {pages}" if entries else "0 / 0"
            status.text = "Choose a picture" if entries else "No supported pictures or folders here"
            grid.clear_widgets()
            scroll.scroll_y = 1
            tasks = []
            start = state["page"] * PAGE_SIZE
            for source, is_folder in entries[start:start+PAGE_SIZE]:
                button = Button(text="", background_normal="", background_color=(0.20, 0.23, 0.30, 1))
                if is_folder:
                    button.text = "Folder\n" + source.name
                    button.font_size = font(15)
                    button.halign = "center"
                    button.valign = "middle"
                    button.shorten = True
                    button.bind(size=lambda widget, size: setattr(widget, "text_size", size))
                    button.bind(on_release=lambda _, path=source: navigate(path))
                else:
                    panel = BoxLayout(orientation="vertical", padding=height(5), spacing=height(4))
                    thumb = Image(fit_mode="contain", nocache=True)
                    name = Label(text=source.name, size_hint_y=None, height=height(24),
                                 font_size=font(13), shorten=True, shorten_from="right",
                                 halign="center", valign="middle")
                    name.bind(size=lambda widget, size: setattr(widget, "text_size", size))
                    panel.add_widget(thumb)
                    panel.add_widget(name)
                    panel.pos, panel.size = button.pos, button.size
                    button.bind(pos=lambda widget, pos, panel=panel: setattr(panel, "pos", pos),
                                size=lambda widget, size, panel=panel: setattr(panel, "size", size))
                    button.add_widget(panel)
                    button.bind(on_release=lambda widget, path=source: select_image(path, widget))
                    tasks.append((source, thumb))
                grid.add_widget(button)
            # Only one worker per gallery; abandon queued stale pages.
            try:
                jobs.get_nowait()
            except queue.Empty:
                pass
            jobs.put_nowait((token, tasks))

        def navigate(directory):
            try:
                directory = Path(directory).expanduser().resolve()
                entries = desktop_gallery_entries(directory)
            except (OSError, ValueError, RuntimeError):
                status.text = "Cannot open this folder."
                return
            state["directory"] = directory
            state["entries"] = entries
            path_input.text = str(directory)
            up.disabled = directory.parent == directory
            show_page(0)

        def select(*args):
            source = state["selected"]
            if source is None or not source.is_file():
                status.text = "Choose an available picture."
                return
            state["attaching"] = True
            popup.dismiss()
            self._prepare_desktop_photo(source)

        def close(*args):
            closed.set()
            if state["token"] is not None:
                state["token"].set()
            grid.clear_widgets()
            if not state["attaching"]:
                self._finish_photo_selection(None, None)

        up.bind(on_release=lambda *_: navigate(state["directory"].parent))
        home_button.bind(on_release=lambda *_: navigate(home))
        go.bind(on_release=lambda *_: navigate(path_input.text))
        path_input.bind(on_text_validate=lambda *_: navigate(path_input.text))
        prev.bind(on_release=lambda *_: show_page(state["page"] - 1))
        next_page.bind(on_release=lambda *_: show_page(state["page"] + 1))
        attach.bind(on_release=select)
        cancel.bind(on_release=lambda *_: popup.dismiss())
        popup.bind(on_dismiss=close)
        try:
            popup.open()
            threading.Thread(target=thumbnail_worker, name="M12GalleryThumbs", daemon=True).start()
            navigate(initial)
        except Exception:
            closed.set()
            popup.dismiss()
            raise

    def _desktop_camera_dialog(self, preview, extra=None):
        """Shared, uncluttered desktop camera layout."""
        layout = BoxLayout(orientation="vertical", padding=height(12), spacing=height(8))
        layout.add_widget(preview)
        status = Label(text="Opening camera...", size_hint_y=None, height=height(32),
                       font_size=font(16), halign="center", valign="middle")
        status.bind(size=lambda widget, size: setattr(widget, "text_size", size))
        layout.add_widget(status)
        if extra is not None:
            layout.add_widget(extra)
        actions = BoxLayout(size_hint_y=None, height=height(54), spacing=height(8))
        capture = Button(text="Take photo", disabled=True, font_size=font(18),
                         background_normal="", background_color=(0.1, 0.4, 0.3, 1))
        cancel = Button(text="Cancel", font_size=font(18))
        actions.add_widget(capture)
        actions.add_widget(cancel)
        layout.add_widget(actions)
        popup = Popup(title="Camera", content=layout, size_hint=(0.86, 0.88),
                      auto_dismiss=False)
        return popup, status, actions, capture, cancel

    def _open_desktop_camera(self):
        if platform == "linux":
            self._open_linux_live_camera()
            return
        # macOS/Windows retain Kivy's native installed camera provider.
        # Android never enters this method; it uses the Android photo picker.
        import tempfile
        import os
        import time
        from kivy.uix.camera import Camera
        try:
            camera = Camera(index=0, resolution=(1280, 720), play=True)
        except Exception:
            self._finish_photo_selection(None, "Unable to open camera. Check system camera permissions.")
            return
        # macOS AVFoundation may supply a sideways portrait-sized frame.
        # Keep the native camera running, but draw its texture separately so
        # the orientation of the saved photo exactly matches the preview.
        mac_camera = platform == "macosx"
        try:
            if mac_camera:
                from utils.macos_camera_orientation import create_macos_camera_preview
                preview = create_macos_camera_preview()
            else:
                preview = camera
            popup, status, actions, capture, cancel = self._desktop_camera_dialog(preview)
            rotate = None
            if mac_camera:
                rotate = Button(text="Rotate", disabled=True, font_size=font(18),
                                size_hint_x=0.65)
                rotate.bind(on_release=preview.rotate)
                actions.add_widget(rotate, index=1)
        except Exception:
            camera.play = False
            raise
        selected = [False]
        deadline = time.monotonic() + 12
        tick = [None]

        def refresh(dt):
            if camera.texture is not None:
                if mac_camera:
                    if not preview.refresh(camera.texture):
                        return True
                    rotate.disabled = False
                capture.disabled = False
                status.text = "Live camera preview"
            elif time.monotonic() >= deadline:
                camera.play = False
                status.text = "Camera unavailable. Check permissions or close other camera apps."
                return False
            return True

        def close(*args):
            if tick[0] is not None:
                tick[0].cancel()
            camera.play = False
            if mac_camera:
                preview.release()
            if not selected[0]:
                self._finish_photo_selection(None, None)

        def take(*args):
            if capture.disabled or camera.texture is None:
                return
            fd, path = tempfile.mkstemp(prefix="m12_capture_", suffix=".png")
            os.close(fd)
            try:
                if mac_camera:
                    preview.save(path)
                else:
                    camera.texture.save(path, flipped=False)
            except Exception:
                Path(path).unlink(missing_ok=True)
                popup.dismiss()
                self.show_voice_notice("Could not capture a webcam picture.")
                return
            selected[0] = True
            popup.dismiss()
            self._prepare_desktop_photo(path, remove_source=True)

        popup.bind(on_dismiss=close)
        capture.bind(on_release=take)
        cancel.bind(on_release=lambda *_: popup.dismiss())
        try:
            popup.open()
            tick[0] = Clock.schedule_interval(refresh, 1 / 30 if mac_camera else 0.1)
        except Exception:
            camera.play = False
            popup.dismiss()
            raise

    def _open_linux_live_camera(self):
        """Automatically open the default webcam and capture the displayed frame."""
        import io
        import os
        import shutil
        from kivy.core.image import Image as CoreImage
        from kivy.uix.spinner import Spinner

        devices = linux_camera_devices()
        choices = [str(device) for device in devices if os.access(device, os.R_OK | os.W_OK)]
        if not devices:
            self._finish_photo_selection(None, "No webcam detected. Connect a webcam and retry.")
            return
        if not choices:
            self._finish_photo_selection(None, "Webcam access denied. Check camera permissions.")
            return
        if not shutil.which("ffmpeg"):
            self._finish_photo_selection(None, "FFmpeg is required. On Zorin: sudo apt install ffmpeg")
            return
        preferred = getattr(self, "_linux_camera_device", None)
        device = preferred if preferred in choices else choices[0]
        preview = Image(fit_mode="contain", nocache=True)
        chooser = Spinner(text=device, values=choices, size_hint_y=None, height=0,
                          opacity=0, disabled=True)
        popup, status, actions, capture, cancel = self._desktop_camera_dialog(preview, chooser)
        still = Button(text="Still photo", size_hint_x=None, width=0, opacity=0,
                       disabled=True, font_size=font(18))
        actions.add_widget(still)
        cancelled = threading.Event()
        self._linux_camera_cancel = cancelled
        state = {"stream": None, "device": device, "seq": -1, "frame": None,
                 "selected": None, "fallback": False, "failed": False,
                 "closed": False, "display_error": None, "tick": None}

        def start(selected_device):
            state.update(device=selected_device, seq=-1, frame=None, failed=False,
                         display_error=None)
            capture.text = "Take photo"
            capture.disabled = True
            chooser.disabled = True
            chooser.opacity = 0
            chooser.height = 0
            still.disabled = True
            still.opacity = 0
            still.size_hint_x = None
            still.width = 0
            preview.texture = None
            status.text = "Opening camera..."
            self.voice_status.text = "Opening camera preview..."
            stream = LinuxCameraPreview(selected_device, cancelled)
            state["stream"] = stream
            try:
                threading.Thread(target=stream.run, name="M12LiveCamera", daemon=True).start()
            except RuntimeError:
                stream.error = "Unable to start live camera."
                stream.finished.set()

        def refresh(dt):
            if state["closed"]:
                return False
            if cancelled.is_set():
                popup.dismiss()
                return False
            stream = state["stream"]
            if stream is None:
                return True
            if stream.finished.is_set():
                if not state["failed"]:
                    state["failed"] = True
                    state["frame"] = None
                    preview.texture = None
                    error = state["display_error"] or stream.error or "Camera preview stopped."
                    status.text = error
                    self.voice_status.text = error
                    capture.text = "Retry"
                    capture.disabled = False
                    if len(choices) > 1:
                        chooser.text = next((c for c in choices if c != state["device"]), state["device"])
                        chooser.disabled = False
                        chooser.height = height(44)
                        chooser.opacity = 1
                    still.disabled = False
                    still.opacity = 1
                    still.size_hint_x = 1
                return True
            sequence, frame = stream.latest_frame()
            if frame and sequence != state["seq"]:
                try:
                    # CoreImage is created only on Kivy's main thread. Retain
                    # exactly the frame shown, not a potentially newer one.
                    preview.texture = CoreImage(io.BytesIO(frame), ext="jpg", nocache=True).texture
                    if preview.texture is None:
                        raise ValueError("No image texture")
                except Exception:
                    state["display_error"] = "Unable to display live camera frames."
                    stream.stop()
                    return True
                state["seq"], state["frame"] = sequence, frame
                capture.disabled = False
                status.text = "Live camera preview"
                self._linux_camera_device = state["device"]
            return True

        def take(*args):
            if state["closed"] or cancelled.is_set():
                return
            if state["failed"]:
                start(chooser.text if len(choices) > 1 else state["device"])
                return
            if capture.disabled or state["frame"] is None:
                return
            state["selected"] = state["frame"]
            popup.dismiss()

        def still_photo(*args):
            if not state["failed"] or state["closed"] or cancelled.is_set():
                return
            state["fallback"] = True
            popup.dismiss()

        def close(*args):
            if state["closed"]:
                return
            state["closed"] = True
            if state["tick"] is not None:
                state["tick"].cancel()
            stream = state["stream"]
            frame = state["selected"]
            fallback = state["fallback"]
            if frame is None and not fallback:
                cancelled.set()
            state["frame"] = None
            state["selected"] = None
            preview.texture = None
            if stream is not None:
                stream.stop()
            self.voice_status.text = "Preparing photo..." if frame else "Closing camera..."

            def finish(photo, error):
                if self._linux_camera_cancel is not cancelled:
                    if photo is not None:
                        photo.remove()
                    return
                self._linux_camera_cancel = None
                if cancelled.is_set() or self._photo_disposed or self.control_mode:
                    if photo is not None:
                        photo.remove()
                    self._finish_linux_camera_cancel()
                elif fallback and not error:
                    self._open_linux_still_camera()
                else:
                    self._finish_photo_selection(photo, error)

            def worker():
                photo, error = None, None
                if stream is not None and not stream.finished.wait(6):
                    error = "Camera is still closing. Try again."
                elif frame is not None and not cancelled.is_set():
                    try:
                        photo = prepare_linux_camera_frame(frame)
                    except Exception:
                        error = "Could not prepare the captured picture."
                if photo is not None and cancelled.is_set():
                    photo.remove()
                    photo = None
                Clock.schedule_once(lambda dt: finish(photo, error), 0)

            try:
                threading.Thread(target=worker, name="M12CameraClose", daemon=True).start()
            except RuntimeError:
                finish(None, "Unable to prepare the captured picture.")

        popup.bind(on_dismiss=close)
        capture.bind(on_release=take)
        cancel.bind(on_release=lambda *_: popup.dismiss())
        still.bind(on_release=still_photo)
        try:
            popup.open()
            start(device)
            state["tick"] = Clock.schedule_interval(refresh, 0.1)
        except Exception:
            cancelled.set()
            popup.dismiss()
            raise

    def _cancel_linux_camera_capture(self):
        cancelled = getattr(self, "_linux_camera_cancel", None)
        if cancelled is not None:
            cancelled.set()

    def _run_linux_camera_capture(self, device, cancelled, done):
        """Capture off the UI thread, then deliver only the private still."""
        def worker():
            photo, error = None, None
            try:
                photo = capture_linux_camera_photo(device, cancelled)
            except (PermissionError, RuntimeError, TimeoutError) as exc:
                error = str(exc)
            except Exception:
                error = "Could not capture a webcam picture. Check the device and try again."
            if photo is not None and cancelled.is_set():
                photo.remove()
                photo = None
            Clock.schedule_once(lambda dt: done(photo, error), 0)
        try:
            threading.Thread(target=worker, name="M12LinuxCamera", daemon=True).start()
        except RuntimeError:
            done(None, "Unable to start the webcam capture.")

    def _finish_linux_camera_cancel(self):
        if not self._photo_disposed:
            self.voice_status.text = (
                "Control Mode" if self.control_mode else
                ("Photo attached. Press Send or Ask by Voice."
                 if self._pending_photo is not None else "AI Mode")
            )
        self._finish_photo_selection(None, None)

    def _open_linux_still_camera(self):
        """One click captures the default webcam; ask only on failure."""
        import os
        import shutil

        devices = linux_camera_devices()
        if not devices:
            self._finish_photo_selection(None, "No webcam detected. Connect a webcam and retry.")
            return
        choices = [str(device) for device in devices if os.access(device, os.R_OK | os.W_OK)]
        if not choices:
            self._finish_photo_selection(None, "Webcam access denied. Check camera permissions.")
            return
        if not shutil.which("ffmpeg"):
            self._finish_photo_selection(None, "FFmpeg is required. On Zorin: sudo apt install ffmpeg")
            return

        # Prefer the last successful device for subsequent captures in this
        # session. With no preference, use the first available V4L2 device.
        preferred = getattr(self, "_linux_camera_device", None)
        device = preferred if preferred in choices else choices[0]
        cancelled = threading.Event()
        self._linux_camera_cancel = cancelled
        self.camera_btn.text = "Taking photo..."
        self.voice_status.text = "Taking photo..."

        def done(photo, error):
            if self._linux_camera_cancel is not cancelled:
                if photo is not None:
                    photo.remove()
                return
            self._linux_camera_cancel = None
            self.camera_btn.text = "Camera"
            if cancelled.is_set() or self._photo_disposed or self.control_mode:
                if photo is not None:
                    photo.remove()
                self._finish_linux_camera_cancel()
                return
            if photo is not None:
                self._linux_camera_device = device
                self._finish_photo_selection(photo, None)
                return
            error = error or "Webcam could not capture a picture."
            if len(choices) > 1:
                self.voice_status.text = error
                try:
                    self._open_linux_camera_choices(choices, device, error)
                except Exception:
                    self._cancel_linux_camera_capture()
                    self._linux_camera_cancel = None
                    self._finish_photo_selection(None, error)
            else:
                self._finish_photo_selection(None, error)

        self._run_linux_camera_capture(device, cancelled, done)

    def _open_linux_camera_choices(self, choices, failed_device, error):
        """Fallback only: another webcam or an explicit retry."""
        from kivy.uix.spinner import Spinner

        layout = BoxLayout(orientation="vertical", padding=height(10), spacing=height(8))
        label = Label(text="Automatic camera capture failed. Choose a webcam and retry.\n" + error)
        label.bind(size=lambda widget, size: setattr(widget, "text_size", size))
        layout.add_widget(label)
        alternative = next((choice for choice in choices if choice != failed_device), failed_device)
        chooser = Spinner(text=alternative, values=choices, size_hint_y=None, height=height(52))
        layout.add_widget(chooser)
        actions = BoxLayout(size_hint_y=None, height=height(52), spacing=height(6))
        capture = Button(text="Take photo")
        cancel = Button(text="Cancel")
        actions.add_widget(capture)
        actions.add_widget(cancel)
        layout.add_widget(actions)
        popup = Popup(title="Webcam", content=layout, size_hint=(0.85, 0.45), auto_dismiss=False)

        cancelled = threading.Event()
        self._linux_camera_cancel = cancelled
        state = {"started": False, "finished": False}

        def close(*args):
            if state["finished"]:
                return
            cancelled.set()
            if not state["started"]:
                state["finished"] = True
                if self._linux_camera_cancel is cancelled:
                    self._linux_camera_cancel = None
                    self._finish_linux_camera_cancel()

        def done(photo, error):
            state["finished"] = True
            if self._linux_camera_cancel is not cancelled:
                if photo is not None:
                    photo.remove()
                popup.dismiss()
                return
            self._linux_camera_cancel = None
            popup.dismiss()
            if cancelled.is_set() or self._photo_disposed or self.control_mode:
                if photo is not None:
                    photo.remove()
                self._finish_linux_camera_cancel()
                return
            if photo is not None:
                self._linux_camera_device = chooser.text
            self._finish_photo_selection(photo, error)

        def take(*args):
            if state["started"] or state["finished"] or cancelled.is_set():
                return
            state["started"] = True
            capture.disabled = True
            chooser.disabled = True
            label.text = "Capturing a picture..."
            self._run_linux_camera_capture(chooser.text, cancelled, done)

        popup.bind(on_dismiss=close)
        capture.bind(on_release=take)
        cancel.bind(on_release=lambda *_: popup.dismiss())
        popup.open()

    def _prepare_desktop_photo(self, source, remove_source=False):
        def decode():
            photo, error = None, None
            try:
                photo = prepare_desktop_image(source)
            except Exception:
                error = "Could not prepare that picture. Select a supported image."
            finally:
                if remove_source:
                    Path(source).unlink(missing_ok=True)
            Clock.schedule_once(lambda dt: self._finish_photo_selection(photo, error), 0)
        threading.Thread(target=decode, name="M12PhotoDecode", daemon=True).start()

    def _finish_photo_selection(self, photo, error):
        self._photo_selecting = False
        self._photo_picker = None
        if self._photo_disposed:
            if photo is not None:
                photo.remove()
            return
        if photo is not None:
            self.remove_pending_photo()
            self._pending_photo = photo
            if photo.preview_only:
                self.show_voice_notice("Camera preview attached. Install the v0.5.5 APK for full resolution.")
            self.voice_status.text = "Photo attached. Press Send or Ask by Voice."
        elif error:
            self.show_voice_notice(error)
            self.voice_status.text = error
        self.set_controls_enabled(True)
        self._refresh_photo_controls()

    def remove_pending_photo(self):
        photo = getattr(self, "_pending_photo", None)
        self._pending_photo = None
        if photo is not None:
            photo.remove()
        self._refresh_photo_controls()

    def dispose_pending_photo(self):
        self._photo_disposed = True
        self._cancel_linux_camera_capture()
        self.remove_pending_photo()
        self._clear_conversation_photos()

    def send_attached_photo(self, question="", by_voice=False):
        photo = getattr(self, "_pending_photo", None)
        if photo is None or self._photo_input_blocked():
            return
        # If Voice was deliberately started after selecting a photo, stop
        # the old microphone session before sending the picture.
        if self.realtime_voice_active or self.continuous_voice:
            self.stop_realtime_voice()
        question = str(question or "").strip()
        if not by_voice and not question:
            question = "Describe this picture."
        self._photo_sending = True
        self.realtime_voice_connecting = bool(by_voice)
        self.realtime_typed_request_active = not by_voice
        self.ai_is_busy = not by_voice
        self.voice_btn.text = "Stop Voice"
        self.voice_status.text = "Sending photo..."
        self.set_controls_enabled(False)
        try:
            service = self._get_realtime_service()
            service.language = self.voice_language
        except Exception:
            self._photo_send_failed()
            return

        if not by_voice:
            self.message_input.text = ""
        generation = self._voice_generation

        def worker():
            try:
                image = photo.data_url()
                if by_voice:
                    ok = service.start_conversation_with_photo(image)
                else:
                    ok = service.send_text(question, image_url=image)
                if not ok:
                    raise RuntimeError("Photo send stopped.")
                self._schedule_voice_callback(
                    lambda dt: self._photo_send_finished(photo, question, by_voice),
                    generation=generation)
            except Exception:
                self._schedule_voice_callback(
                    lambda dt: self._photo_send_failed(), generation=generation)

        # Associate the accepted photo with this exact in-memory chat block.
        # The persisted transcript still contains only the plain placeholder.
        self._photo_chat_index = len(self._split_chat_blocks(self.chat_text))
        self.append_message(speaker="You", message="[Photo attached]" +
                            ((" " + question) if not by_voice else " (voice question)"))
        threading.Thread(target=worker, name="M12PhotoSend", daemon=True).start()

    def _photo_send_finished(self, photo, question, by_voice):
        self._photo_sending = False
        if self._pending_photo is photo:
            index = getattr(self, "_photo_chat_index", None)
            blocks = self._split_chat_blocks(self.chat_text)
            if (not getattr(self, "_photo_disposed", False) and isinstance(index, int)
                    and 0 <= index < len(blocks) and blocks[index].startswith("You:\n[Photo attached]")):
                try:
                    self._conversation_photos().remember(index, photo.path)
                except (OSError, TypeError, ValueError):
                    self.log_system("ERROR", "Photo was sent but its local preview could not be retained.")
            self.remove_pending_photo()
            self._photo_chat_index = None
            self._chat_refresh_pending = True
            self.flush_chat_refresh()
        if by_voice:
            self._finish_realtime_started()
            self.voice_status.text = "Photo sent. Ask your question now."
        else:
            self._refresh_photo_controls()

    def _photo_send_failed(self):
        self._photo_sending = False
        # Retire the failed session: a late request may not resume or send again.
        # Keep the prepared photo locally so the user can explicitly retry.
        self.stop_realtime_voice()
        self.show_voice_notice("Photo send failed or was stopped. You can retry.")
        self.voice_status.text = "Photo send failed or was stopped."

    def send_message(
        self,
        instance=None,
    ):
        if getattr(self, "_voice_stopping", False):
            return
        user_message = (
            self.message_input.text.strip()
        )

        photo = getattr(self, "_pending_photo", None)
        if not user_message and photo is None:
            return

        if AIActions.is_stop_voice_command(user_message):
            self.message_input.text = ""
            self.stop_realtime_voice()
            return

        # Global mode commands must bypass all busy checks.
        if self.handle_global_mode_command(
            user_message,
            source="typed",
        ):
            self.message_input.text = ""
            return

        if self.voice_is_busy or self.ai_is_busy or getattr(self, "_photo_selecting", False):
            return

        from services.conversation_photos import is_local_photo_request
        if is_local_photo_request(user_message):
            self.message_input.text = ""
            self.process_message(user_message=user_message, source="typed")
            return

        if photo is not None:
            if self.control_mode:
                self.show_voice_notice("Switch to AI Mode to send a photo, or remove it.")
                return
            self.send_attached_photo(question=user_message)
            return

        self.message_input.text = ""

        self.process_message(
            user_message=user_message,
            source="typed",
        )

    # -------------------------------------------------------------
    # Shared processing for typed and voice messages
    # -------------------------------------------------------------
    def process_message(
        self,
        user_message,
        source="typed",
    ):
        user_message = str(
            user_message
        ).strip()

        if not user_message:
            self.set_controls_enabled(True)
            return

        self.ai_is_busy = True
        self.set_controls_enabled(False)

        if source == "voice":
            if self.control_mode:
                self.voice_status.text = (
                    "Processing M12 command..."
                )
            else:
                self.voice_status.text = (
                    "Processing AI question..."
                )

        self.append_message(
            speaker="You",
            message=user_message,
        )

        local_photo_answer = self._handle_local_photo_request(user_message)
        if local_photo_answer is not None:
            self.append_message(speaker="M12 AI", message=local_photo_answer)
            self.ai_is_busy = False
            self.set_controls_enabled(True)
            self.voice_btn.text = "Stop Voice" if (self.realtime_voice_active or self.continuous_voice) else "Voice"
            self.voice_status.text = local_photo_answer
            if source == "voice" and self.continuous_voice and not self.realtime_voice_active:
                self._schedule_voice_callback(self.begin_voice_cycle, 1.8)
            return

        # Reserved mode commands always work in either mode and
        # never go to a plugin or OpenAI.
        mode_command = self.get_mode_command(
            user_message
        )

        if mode_command == "ai":
            answer = self.set_mode(
                control_mode=False,
                announce=True,
            )
            self.finish_local_command(
                answer
            )
            return

        if mode_command == "control":
            answer = self.set_mode(
                control_mode=True,
                announce=True,
            )
            self.finish_local_command(
                answer
            )
            return

        # CONTROL MODE:
        # Only local M12 application commands are accepted.
        if self.control_mode:
            try:
                handled, local_answer = AIActions.execute(
                    message=user_message,
                    ai_screen=self,
                )
            except Exception as error:
                handled = True
                local_answer = (
                    "Local command error: "
                    f"{type(error).__name__}: {error}"
                )

            if handled:
                self.finish_local_command(
                    local_answer
                )
                return

            try:
                plugin_handled, plugin_answer = (
                    self.ai_router.process_local(
                        message=user_message,
                        ai_screen=self,
                    )
                )
            except Exception as error:
                plugin_handled = True
                plugin_answer = (
                    "Plugin command error: "
                    f"{type(error).__name__}: {error}"
                )

            if plugin_handled:
                self.finish_local_command(
                    plugin_answer
                )
                return

            self.finish_unrecognized_control_command(
                user_message
            )
            return

        # AI MODE:
        # Typed requests check M12 local skills first. This lets Weather,
        # Notes, Calendar, and other local capabilities answer with live
        # device/app data before falling back to OpenAI.
        if source == "typed":
            try:
                local_handled, local_answer = (
                    self.ai_router.process_local(
                        message=user_message,
                        ai_screen=self,
                    )
                )
            except Exception as error:
                local_handled = False
                local_answer = ""
                print(
                    "Typed local routing error: "
                    f"{type(error).__name__}: {error}"
                )

            if local_handled:
                self.append_message(
                    speaker="M12 AI",
                    message=str(local_answer or "").strip(),
                )

                self.handle_structured_skill_result()

                self.ai_is_busy = False
                self.set_controls_enabled(True)
                self.voice_btn.text = "Stop Voice" if self.realtime_voice_active else "Voice"
                self.voice_status.text = "AI Mode"
                return

        # One AI channel for both keyboard and microphone input.
        # Typed local device commands were already checked above. Every other
        # typed AI request now enters the same tool-capable Realtime session
        # used by spoken requests, even when the Voice button was never
        # started. RealtimeVoiceService keeps the normal microphone off for
        # keyboard-only turns and enables it only for an explicit Music
        # Recognition sample.
        if source == "typed":
            self.realtime_typed_request_active = True
            self.voice_status.text = "Realtime answering..."

            self.voice_btn.text = "Stop Voice"
            self.set_controls_enabled(False)
            try:
                service = self._get_realtime_service()
                service.language = self.voice_language
            except Exception as error:
                self._finish_typed_realtime_send_error(f"{type(error).__name__}: {error}")
                return
            threading.Thread(
                target=self._send_typed_realtime_request_worker,
                args=(user_message, service, self._voice_generation),
                daemon=True,
            ).start()
            return

        # Legacy non-Realtime path retained only for non-typed callers.
        self.show_ai_screen_for_question()

        # Create an empty answer immediately. Text will appear
        # incrementally as OpenAI streams it.
        self.append_message(
            speaker="M12 AI",
            message="",
        )

        self.streaming_answer = ""
        self.streaming_spoken_length = 0

        # Typed AI requests are text-only.
        # Voice requests keep the spoken-answer queue.
        if source == "voice":
            self.start_streaming_speech_queue()
        else:
            self.speech_queue = None
            self.speech_is_busy = False

        threading.Thread(
            target=self.request_ai_response,
            args=(user_message, self._voice_generation),
            daemon=True,
        ).start()


    def _send_typed_realtime_request_worker(self, user_message, service, generation):
        try:
            service.send_text(user_message)
        except Exception as error:
            message = f"{type(error).__name__}: {error}"
            self._schedule_voice_callback(
                lambda dt: self._finish_typed_realtime_send_error(message),
                generation=generation)

    def _finish_typed_realtime_send_error(
        self,
        error_message,
    ):
        if not self.realtime_voice_active and not self.realtime_voice_connecting:
            self.stop_realtime_voice()
        self.realtime_typed_request_active = False
        self.ai_is_busy = False
        self.set_controls_enabled(True)

        if self.realtime_voice_active:
            self.voice_btn.text = "Stop Voice"
        else:
            self.voice_btn.text = "Voice"

        self.voice_status.text = (
            "Realtime text request failed: "
            + str(error_message)
        )


    def is_clear_ai_request(self, message):
        """Return True only for an intentional voice request to AI."""
        import re
        import unicodedata

        text = str(message).strip().lower().replace("’", "'")
        text = unicodedata.normalize("NFKD", text)
        text = "".join(
            character for character in text
            if not unicodedata.combining(character)
        )
        text = re.sub(r"[^a-z0-9а-яё\s']+", " ", text)
        text = " ".join(text.split())

        if not text:
            return False

        # Local plugin commands must be allowed through to AIRouter.
        # Notes filtering examples:
        #   "show work notes"
        #   "filter notes by personal"
        #   "open shopping notes"
        note_command_words = (
            "note",
            "notes",
        )

        if any(
            word in text.split()
            for word in note_command_words
        ):
            return True

        # Explicitly addressing the assistant always means AI.
        ai_prefixes = (
            "ai ", "m12 ", "m 12 ", "assistant ",
            "hey ai ", "hello ai ", "ask ai ",
        )
        if text in {"ai", "m12", "m 12", "assistant"}:
            return True
        if text.startswith(ai_prefixes):
            return True

        # Normal information questions.
        question_starts = (
            "what ", "who ", "when ", "where ", "why ", "how ",
            "which ", "whose ", "is ", "are ", "am ", "do ",
            "does ", "did ", "can ", "could ", "would ", "should ",
            "will ", "tell me ", "explain ", "describe ",
            "weather ", "forecast ", "temperature ",
            "что ", "кто ", "когда ", "где ", "почему ", "как ",
            "какая ", "какой ", "какие ", "сколько ",
            "расскажи ", "объясни ", "покажи мне ",
        )
        return text.startswith(question_starts)

    def show_voice_notice(self, text, seconds=1.6):
        """Show a short visible message even when the AI screen is hidden."""
        label = Label(
            text=str(text),
            font_size=font(22),
            halign="center",
            valign="middle",
        )
        label.bind(
            size=lambda instance, value: setattr(
                instance,
                "text_size",
                value,
            )
        )

        popup = Popup(
            title="M12 Voice",
            content=label,
            size_hint=(0.82, 0.24),
            auto_dismiss=True,
        )
        popup.open()
        Clock.schedule_once(
            lambda dt: popup.dismiss(),
            seconds,
        )

    def finish_unrecognized_control_command(
        self,
        message,
    ):
        """Reject an unknown Control Mode command without calling AI."""
        self.show_voice_notice(
            f'Command not recognized: "{message}"'
        )

        self.append_message(
            speaker="M12 Control",
            message=(
                "Command not recognized. "
                "Say 'AI mode' to return to AI conversation."
            ),
        )

        self.ai_is_busy = False
        self.set_controls_enabled(True)

        if self.continuous_voice:
            self.voice_btn.text = "Stop Voice"
            self.voice_status.text = "Listening again..."
            self._schedule_voice_callback(
                self.begin_voice_cycle,
                1.4,
            )
        else:
            self.voice_btn.text = "Voice"
            self.voice_status.text = "Control Mode"

    def finish_unrecognized_voice_command(self, message):
        self.show_voice_notice(
            f'Command not recognized: "{message}"'
        )

        self.append_message(
            speaker="M12 AI",
            message=(
                "Command not recognized. Say an app command such as "
                "'Open Notes', or begin a question with 'AI'."
            ),
        )

        self.ai_is_busy = False
        self.set_controls_enabled(True)

        if self.continuous_voice:
            self.voice_btn.text = "Stop Voice"
            self.voice_status.text = "Listening again..."
            self._schedule_voice_callback(self.begin_voice_cycle, 1.8)
        else:
            self.voice_btn.text = "Voice"
            self.voice_status.text = "Voice ready"

    def show_ai_screen_for_question(self):
        manager = self.manager
        if manager is None or manager.current == self.name:
            return

        current = manager.current
        if current and manager.has_screen(current):
            self.return_screen = current
            self.navigation_history = [current]

        manager.current = self.name

    def finish_local_command(self, answer):
        self.show_voice_notice(answer)

        self.append_message(
            speaker="M12 AI",
            message=answer,
        )

        self.ai_is_busy = False
        self.set_controls_enabled(True)

        if self.continuous_voice:
            self.voice_btn.text = "Stop Voice"
            self.voice_status.text = "Listening again..."

            self._schedule_voice_callback(
                self.begin_voice_cycle,
                1.8,
            )
        else:
            self.voice_btn.text = "Voice"
            self.voice_status.text = "Voice ready"

    def request_ai_response(self, user_message, generation):
        try:
            answer = self.ai_router.process_ai_stream(
                message=user_message,
                on_delta=lambda delta: self._schedule_voice_callback(
                    lambda dt: self.apply_ai_delta(delta), generation=generation),
            )
        except Exception as error:
            answer = f"AI router error: {type(error).__name__}: {error}"
        self._schedule_voice_callback(
            lambda dt: self.finish_streaming_response(answer), generation=generation)

    def receive_ai_delta(
        self,
        delta,
    ):
        """
        Called from the worker thread for each text fragment.
        """
        Clock.schedule_once(
            lambda dt: self.apply_ai_delta(
                delta
            ),
            0,
        )

    def apply_ai_delta(
        self,
        delta,
    ):
        self.streaming_answer += str(
            delta
        )

        self.replace_last_ai_message(
            self.streaming_answer
        )

        self.enqueue_completed_sentences()

    def replace_last_ai_message(
        self,
        answer,
    ):
        marker = "\n\nM12 AI:\n"
        position = self.chat_text.rfind(
            marker
        )

        if position < 0:
            self.append_message(
                speaker="M12 AI",
                message=answer,
            )
            return

        self.chat_text = (
            self.chat_text[:position]
            + marker
            + str(answer)
        )

        self.schedule_chat_refresh()
        self.schedule_conversation_save()

    def schedule_chat_refresh(
        self,
        delay=0.06,
    ):
        """
        Refresh the visible conversation at most about 16 times per second.

        Replacing TextInput.text for every tiny streaming token causes visible
        flashing and selection loss, especially with the pygame window backend.
        """
        self._chat_refresh_pending = True

        if self._chat_refresh_event is not None:
            return

        self._chat_refresh_event = Clock.schedule_once(
            self.flush_chat_refresh,
            delay,
        )

    def flush_chat_refresh(
        self,
        dt=0,
    ):
        self._chat_refresh_event = None

        if not self._chat_refresh_pending:
            return

        self._chat_refresh_pending = False

        scroll_widget = getattr(
            self,
            "chat_scroll",
            None,
        )

        old_scroll_y = (
            getattr(
                scroll_widget,
                "scroll_y",
                0,
            )
            if scroll_widget is not None
            else 0
        )

        self.render_chat_text()

        if self._chat_auto_follow:
            Clock.schedule_once(
                self.scroll_to_bottom,
                0,
            )
            Clock.schedule_once(
                self.scroll_to_bottom,
                0.04,
            )
            return

        if scroll_widget is not None:
            def restore_scroll(dt):
                scroll_widget.scroll_y = old_scroll_y

            Clock.schedule_once(
                restore_scroll,
                0,
            )

    def finish_streaming_response(
        self,
        answer,
    ):
        final_answer = str(
            answer
        ).strip()

        if (
            final_answer
            and final_answer != self.streaming_answer.strip()
        ):
            self.streaming_answer = final_answer
            self.replace_last_ai_message(
                final_answer
            )

        self._chat_refresh_pending = True
        self.flush_chat_refresh()

        self.enqueue_completed_sentences(
            flush=True
        )

        if self.speech_queue is not None:
            self.speech_queue.put(
                None
            )

        self.ai_is_busy = False
        self.set_controls_enabled(True)

        if not self.streaming_answer.strip():
            self.finish_speaking_answer(
                "Empty AI response"
            )

    def start_streaming_speech_queue(self):
        self.speech_queue = queue.Queue()
        self.speech_is_busy = True
        self.voice_status.text = "Answering..."
        self.voice_btn.text = "Stop Voice"
        self.voice_btn.disabled = False
        if self.voice_service is None:
            self.voice_service = VoiceService()
            self.voice_service.set_transcription_language(self.voice_language, save=False)
        threading.Thread(target=self.streaming_speech_worker,
                         args=(self.speech_queue, self.voice_service, self._voice_generation),
                         daemon=True).start()

    def enqueue_completed_sentences(
        self,
        flush=False,
    ):
        text = self.streaming_answer

        if flush:
            boundary = len(text)
        else:
            matches = list(
                re.finditer(
                    r"[.!?](?:\s|$)",
                    text,
                )
            )

            if not matches:
                return

            boundary = matches[-1].end()

        if boundary <= self.streaming_spoken_length:
            return

        chunk = text[
            self.streaming_spoken_length:boundary
        ].strip()

        self.streaming_spoken_length = boundary

        if chunk and self.speech_queue is not None:
            self.speech_queue.put(
                chunk
            )

    def streaming_speech_worker(self, speech_queue, service, generation):
        error_message = ""
        try:
            while generation == self._voice_generation:
                item = speech_queue.get()
                if item is None or generation != self._voice_generation:
                    break
                service.speak_text(item)
        except Exception as error:
            error_message = f"{type(error).__name__}: {error}"
        self._schedule_voice_callback(
            lambda dt: self.finish_speaking_answer(error_message), generation=generation)

    def finish_speaking_answer(
        self,
        error_message="",
    ):
        self.speech_is_busy = False
        self.set_controls_enabled(True)

        if error_message:
            self.voice_status.text = (
                "Voice answer failed"
            )
        else:
            self.voice_status.text = (
                "Voice ready"
            )

        if self.continuous_voice:
            self.voice_btn.text = "Stop Voice"
            self.voice_status.text = (
                "Listening again..."
            )

            self._schedule_voice_callback(
                self.begin_voice_cycle,
                0.55,
            )
        else:
            self.voice_btn.text = "Voice"

            if (
                self.manager
                and self.manager.current == self.name
            ):
                self.message_input.focus = True

    # -------------------------------------------------------------
    # Controls
    # -------------------------------------------------------------
    def set_controls_enabled(
        self,
        enabled,
    ):
        stopping = getattr(self, "_voice_stopping", False)
        disabled = not enabled or stopping

        self.voice_btn.disabled = stopping or (disabled and not (
            self.realtime_voice_active or self.realtime_voice_connecting
            or self.realtime_typed_request_active or self.continuous_voice
            or self.voice_is_busy or self.speech_is_busy
        ))
        self.send_btn.disabled = disabled
        self.clear_btn.disabled = disabled
        self.copy_btn.disabled = disabled
        self.back_btn.disabled = disabled
        self.mode_btn.disabled = stopping
        self.language_btn.disabled = stopping
        self._refresh_photo_controls()

    # -------------------------------------------------------------
    # Append message
    # -------------------------------------------------------------
    def on_chat_touch_down(
        self,
        instance,
        touch,
    ):
        target = (
            self.chat_scroll
            if hasattr(
                self,
                "chat_scroll",
            )
            else self.chat_view
        )

        if not target.collide_point(
            *touch.pos
        ):
            return False

        self._chat_auto_follow = False
        return False

    def on_system_log_touch_down(
        self,
        instance,
        touch,
    ):
        target = (
            self.system_log_scroll
            if (
                platform == "android"
                and hasattr(
                    self,
                    "system_log_scroll",
                )
            )
            else self.system_log_view
        )

        if not target.collide_point(
            *touch.pos
        ):
            return False

        self._log_auto_follow = False
        return False

    def append_message(
        self,
        speaker,
        message,
    ):
        speaker_text = str(speaker)
        message_text = str(message)

        self._chat_auto_follow = True
        self._log_auto_follow = True

        if speaker_text == "You":
            self.log_system(
                "USER",
                message_text,
            )
        elif message_text.strip():
            self.log_system(
                "AI",
                message_text,
            )

        self.chat_text += (
            f"\n\n{str(speaker)}:\n"
            f"{str(message)}"
        )

        self._chat_refresh_pending = True
        self.flush_chat_refresh()
        self.schedule_conversation_save()

        Clock.schedule_once(
            self.scroll_to_bottom,
            0,
        )
        Clock.schedule_once(
            self.scroll_to_bottom,
            0.05,
        )

    def copy_chat_text(
        self,
        instance=None,
    ):
        """
        Copy selected text, or the full conversation when nothing is selected.

        macOS uses pbcopy directly because Kivy's pygame clipboard provider
        can crash the application.
        """
        selected = ""

        if platform != "android":
            try:
                selected = str(
                    self.chat_view.selection_text
                ).strip()
            except Exception:
                selected = ""

        text_to_copy = (
            selected
            if selected
            else self.chat_text
        )

        try:
            if sys.platform == "darwin":
                subprocess.run(
                    ["pbcopy"],
                    input=text_to_copy,
                    text=True,
                    check=True,
                )
            else:
                Clipboard.copy(
                    text_to_copy
                )

            self.voice_status.text = (
                "Selected text copied"
                if selected
                else "Conversation copied"
            )

        except Exception as error:
            self.voice_status.text = (
                "Copy failed: "
                f"{type(error).__name__}: {error}"
            )

    def restore_chat_scroll(
        self,
        scroll_y,
    ):
        return None

    def scroll_to_bottom(
        self,
        dt=0,
    ):
        """
        Keep the newest conversation text visible automatically.
        """
        if not self._chat_auto_follow:
            return

        if hasattr(
            self,
            "chat_scroll",
        ):
            self.chat_scroll.scroll_y = 0
            return

        try:
            end_index = len(
                self.chat_view.text
            )

            cursor = (
                self.chat_view.get_cursor_from_index(
                    end_index
                )
            )

            self.chat_view.cursor = cursor

            ensure_visible = getattr(
                self.chat_view,
                "_ensure_cursor_visible",
                None,
            )

            if callable(ensure_visible):
                ensure_visible()

        except Exception as error:
            print(
                "AI chat auto-scroll error: "
                f"{type(error).__name__}: {error}"
            )

    # -------------------------------------------------------------
    # Clear conversation
    # -------------------------------------------------------------
    def clear_chat(
        self,
        instance=None,
    ):
        if self.voice_is_busy or self.ai_is_busy or getattr(self, "_photo_sending", False) or getattr(self, "_photo_selecting", False):
            return

        store = getattr(self, "_conversation_photo_store", None)
        if store is not None and store.indices() and self.realtime_voice_service is not None:
            self.stop_realtime_voice()
        self.remove_pending_photo()
        self._clear_conversation_photos()
        self.continuous_voice = False
        self.voice_btn.text = "Voice"

        self.ai_router.clear_memory()
        self.delete_conversation_history()

        self.chat_text = (
            "M12 AI:\n"
            "Conversation and session memory cleared. "
            "How can I help?"
        )

        if self._chat_refresh_event is not None:
            self._chat_refresh_event.cancel()
            self._chat_refresh_event = None

        self._chat_refresh_pending = False
        self._chat_auto_follow = True
        self._log_auto_follow = True
        self.render_chat_text()
        self.message_input.text = ""
        self.voice_status.text = (
            "Control Mode"
            if self.control_mode
            else "AI Mode"
        )

        self.set_controls_enabled(True)
        self.save_conversation_history()

        Clock.schedule_once(
            self.scroll_to_bottom,
            0.05,
        )

    # -------------------------------------------------------------
    # Navigation
    # -------------------------------------------------------------
    def go_back(
        self,
        instance=None,
    ):
        if self.voice_is_busy or self.ai_is_busy:
            return

        self.continuous_voice = False
        self.voice_btn.text = "Voice"

        target = self.return_screen

        if (
            not target
            or target == "ai"
            or not self.manager.has_screen(target)
        ):
            target = "home"

        self.manager.current = target