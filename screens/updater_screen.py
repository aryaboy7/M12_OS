from kivy.clock import Clock
from kivy.core.window import Window
from kivy.metrics import dp
from kivy.utils import platform
from kivy.uix.screenmanager import Screen
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.label import Label
from kivy.uix.scrollview import ScrollView

from config.version import VERSION
from utils.config_manager import ConfigManager
from utils.updater import Updater
from utils.system_header import create_system_header
from utils.ui_scale import (
    title_font,
    button_font,
    text_font,
    button_height,
    padding_size,
    spacing_size,
)


class UpdaterScreen(Screen):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)

        self.config = ConfigManager()
        self.updater = Updater(config=self.config)

        self.latest_info = None
        self.downloaded_zip = None

        root = BoxLayout(
            orientation="vertical",
            padding=padding_size(),
            spacing=spacing_size(),
        )
        self.root_layout = root
        self._insets_generation = 0
        self._insets_active = False
        self._status_generation = 0
        self._apply_bottom_clearance(0)

        self.system_header = create_system_header(
            title="Updater",
            back_callback=self.go_back,
            status_provider=self.get_system_status_text,
            ai_active=False,
        )
        root.add_widget(self.system_header)

        self.scroll = ScrollView(
            size_hint=(1, 1),
            do_scroll_x=False,
            do_scroll_y=True,
            bar_width=dp(6),
        )
        # One scrolling viewport contains both the status and every action.
        # A short display must never push a fixed action below the viewport.
        self.update_content = BoxLayout(
            orientation="vertical",
            size_hint_y=None,
            spacing=spacing_size(),
            padding=(0, 0, 0, dp(12) if platform == "android" else 0),
        )
        self.update_content.bind(minimum_height=self.update_content.setter("height"))

        self.status = Label(
            text=(
                f"Current version: {VERSION}\n\n"
                "Updater uses GitHub Releases.\n\n"
                "Release tag example:\n"
                "M12_OS0.4.17\n\n"
                "ZIP asset example:\n"
                "M12_OS0_4_17.zip"
            ),
            font_size=text_font(),
            size_hint_y=None,
            halign="left",
            valign="top",
            padding=(padding_size(), padding_size()),
        )

        self.status.bind(
            width=lambda inst, val: setattr(inst, "text_size", (max(1, val - 2 * padding_size()), None))
        )

        self.status.bind(
            texture_size=lambda inst, val: setattr(inst, "height", val[1] + padding_size())
        )

        self.update_content.add_widget(self.status)
        self.scroll.add_widget(self.update_content)
        root.add_widget(self.scroll)

        check_btn = Button(
            text="1. Check Latest Release",
            font_size=button_font(),
            size_hint=(1, None),
            height=self._action_height(),
            background_normal="",
            background_color=(0.12, 0.20, 0.35, 1),
        )
        check_btn.bind(on_press=self.check_update)
        self.check_btn = check_btn
        self.update_content.add_widget(check_btn)

        self.download_btn = Button(
            text="2. Download ZIP",
            font_size=button_font(),
            size_hint=(1, None),
            height=self._action_height(),
            disabled=True,
            background_normal="",
            background_color=(0.10, 0.15, 0.25, 1),
        )
        self.download_btn.bind(on_press=self.download_update)
        self.update_content.add_widget(self.download_btn)

        self.install_btn = Button(
            text="3. Install ZIP",
            font_size=button_font(),
            size_hint=(1, None),
            height=self._action_height(),
            disabled=True,
            background_normal="",
            background_color=(0.10, 0.15, 0.25, 1),
        )
        self.install_btn.bind(on_press=self.install_update)
        self.update_content.add_widget(self.install_btn)

        self.restart_btn = Button(
            text="4. Restart M12 OS",
            font_size=button_font(),
            size_hint=(1, None),
            height=self._action_height(),
            disabled=True,
            background_normal="",
            background_color=(0.10, 0.15, 0.25, 1),
        )
        self.restart_btn.bind(on_press=self.restart_app)
        self.update_content.add_widget(self.restart_btn)

        self.add_widget(root)

    def _action_height(self):
        if platform == "android":
            return max(button_height(), dp(48), button_font() * 1.35)
        return button_height()

    def _apply_bottom_clearance(self, native_bottom):
        pad = padding_size()
        bottom = pad
        if platform == "android":
            # Keep a conservative fallback even if the system has already
            # inset Kivy or native inset reporting is temporarily unavailable.
            bottom = max(pad, dp(56), max(0, native_bottom) + dp(8))
        self.root_layout.padding = (pad, pad, pad, bottom)

    def on_enter(self, *args):
        if platform == "android" and not self._insets_active:
            self._insets_active = True
            Window.bind(size=self._on_window_resize)
            self._on_window_resize()
        return super().on_enter(*args)

    def on_leave(self, *args):
        if self._insets_active:
            self._insets_active = False
            self._insets_generation += 1
            Window.unbind(size=self._on_window_resize)
        return super().on_leave(*args)

    def _on_window_resize(self, *_args):
        # A Fold posture/orientation change can change scaling and nav insets.
        self._insets_generation += 1
        generation = self._insets_generation
        for button in (self.check_btn, self.download_btn,
                       self.install_btn, self.restart_btn):
            button.height = self._action_height()
            button.font_size = button_font()
        self.root_layout.spacing = spacing_size()
        self.update_content.spacing = spacing_size()
        self.status.font_size = text_font()
        self.status.padding = (padding_size(), padding_size())
        Clock.schedule_once(
            lambda dt: self._refresh_android_insets(generation), 0.2
        )

    def _refresh_android_insets(self, generation):
        if not self._insets_active or generation != self._insets_generation:
            return
        try:
            from android.runnable import run_on_ui_thread
            from jnius import autoclass

            @run_on_ui_thread
            def read_insets():
                native_bottom = 0
                try:
                    activity = autoclass("org.kivy.android.PythonActivity").mActivity
                    decor = activity.getWindow().getDecorView()
                    insets = decor.getRootWindowInsets()
                    sdk = autoclass("android.os.Build$VERSION").SDK_INT
                    if insets is not None:
                        if sdk >= 30:
                            types = autoclass("android.view.WindowInsets$Type")
                            native_bottom = int(insets.getInsetsIgnoringVisibility(
                                types.navigationBars()
                            ).bottom)
                        else:
                            native_bottom = int(insets.getStableInsetBottom())
                except Exception:
                    # Older or temporarily detached Android views can fail.
                    pass
                Clock.schedule_once(
                    lambda dt: self._accept_android_insets(generation, native_bottom),
                    0,
                )
            read_insets()
        except Exception:
            self._accept_android_insets(generation, 0)

    def _accept_android_insets(self, generation, native_bottom):
        if self._insets_active and generation == self._insets_generation:
            self._apply_bottom_clearance(native_bottom)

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

    def set_status(self, text, show_restart=False):
        self.status.text = text
        self._status_generation += 1
        generation = self._status_generation

        def reveal(dt):
            if generation == self._status_generation:
                # Restart is the final item, so anchoring the viewport to the
                # bottom exposes it even when the status text fills a screen.
                self.scroll.scroll_y = 0 if show_restart else 1

        Clock.schedule_once(reveal, 0.1)

    def check_update(self, instance):
        self.set_status("Checking latest GitHub Release...")

        self.download_btn.disabled = True
        self.install_btn.disabled = True
        self.restart_btn.disabled = True

        Clock.schedule_once(lambda dt: self._do_check(), 0.1)

    def _do_check(self):
        info = self.updater.check()
        self.latest_info = info

        if info.get("error"):
            self.set_status(
                "Update check failed:\n\n"
                + info.get("error", "Unknown error")
            )
            return

        remote = info.get("version", "unknown")
        tag = info.get("tag", "")
        asset = info.get("asset_name", "")
        message = info.get("notes") or info.get("message") or ""

        if info.get("update_available"):
            self.set_status(
                "Update Available\n\n"
                f"Current: {VERSION}\n"
                f"Latest: {remote}\n\n"
                f"Tag:\n{tag}\n\n"
                f"Asset:\n{asset}\n\n"
                f"{message}\n\n"
                "Press Download ZIP."
            )
            self.download_btn.disabled = False
        else:
            self.set_status(
                "No update available.\n\n"
                f"Current: {VERSION}\n"
                f"Latest: {remote}\n\n"
                f"Tag:\n{tag}\n\n"
                f"Asset:\n{asset}"
            )

    def download_update(self, instance):
        if not self.latest_info:
            self.set_status("Check latest release first.")
            return

        file_url = self.latest_info.get("file_url")

        if not file_url:
            self.set_status(
                "No ZIP asset found in latest GitHub Release.\n\n"
                "Release must contain asset like:\n"
                "M12_OS0_4_17.zip"
            )
            return

        self.set_status("Downloading update ZIP...")
        self.download_btn.disabled = True

        Clock.schedule_once(lambda dt: self._do_download(file_url), 0.1)

    def _do_download(self, file_url):
        result = self.updater.download(file_url)

        if result.get("ok"):
            self.downloaded_zip = result.get("path")
            filename = self.downloaded_zip.split("/")[-1]

            self.set_status(
                "Download complete.\n\n"
                f"File:\n{filename}\n\n"
                "Press Install ZIP."
            )

            self.install_btn.disabled = False
        else:
            self.set_status(
                "Download failed:\n\n"
                + result.get("error", "Unknown error")
            )

            self.download_btn.disabled = False

    def install_update(self, instance):
        self.set_status(
            "Installing update...\n\n"
            "Creating backup first."
        )

        self.install_btn.disabled = True

        Clock.schedule_once(lambda dt: self._do_install(), 0.1)

    def _do_install(self):
        result = self.updater.install_zip(self.downloaded_zip)

        if result.get("ok"):
            self.set_status(
                "Update installed.\n\n"
                f"Files copied: {result.get('files_copied')}\n"
                f"Files skipped: {result.get('files_skipped')}\n\n"
                "Backup created.\n\n"
                "Press Restart M12 OS.",
                show_restart=True,
            )

            self.restart_btn.disabled = False
        else:
            self.set_status(
                "Install failed:\n\n"
                + result.get("error", "Unknown error")
            )

            self.install_btn.disabled = False

    def restart_app(self, instance):
        if self.restart_btn.disabled:
            return
        self.restart_btn.disabled = True
        self.set_status("Restarting M12 OS...", show_restart=True)

        def finish(ok, message):
            if not ok:
                self.restart_btn.disabled = False
                self.set_status(message, show_restart=True)

        Clock.schedule_once(lambda dt: self.updater.restart_app(on_result=finish), 0.2)

    def go_back(self, instance=None):
        self.manager.current = "settings"
