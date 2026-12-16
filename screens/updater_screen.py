from threading import Thread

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
        self.downloaded_apk = None
        self._busy = False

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
                + ("Check for a new Android APK. Updates are verified before Android asks you to install."
                   if platform == "android"
                   else "Check GitHub for a source ZIP update.")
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
            text="2. Download and Install APK" if platform == "android" else "2. Download ZIP",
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
            text="3. Install APK / Retry" if platform == "android" else "3. Install ZIP",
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

    def _work(self, operation, complete):
        """Run network and backup operations off the Kivy UI thread."""
        def run():
            try:
                result = operation()
            except Exception as error:
                result = {"ok": False, "error": str(error)}
            Clock.schedule_once(lambda dt: complete(result), 0)
        Thread(target=run, daemon=True).start()

    def _set_busy(self, busy):
        self._busy = busy
        self.check_btn.disabled = busy

    def check_update(self, instance):
        if self._busy:
            return
        self._set_busy(True)
        self.latest_info = None
        self.downloaded_zip = None
        self.downloaded_apk = None
        self.set_status("Checking latest GitHub Release...")
        self.download_btn.disabled = True
        self.install_btn.disabled = True
        self.restart_btn.disabled = True
        self._work(self.updater.check, self._show_check_result)

    def _show_check_result(self, info):
        self._set_busy(False)
        self.latest_info = info
        if info.get("error"):
            self.set_status("Update check failed:\n\n" + info["error"])
            return

        remote = info.get("version", "unknown")
        tag = info.get("tag", "")
        asset = info.get("asset_name", "")
        message = info.get("notes") or info.get("message") or ""
        installed = info.get("installed_apk")
        current = f"Current version: {VERSION}"
        if installed and installed != VERSION:
            current += f"\nInstalled APK: {installed}"

        if info.get("update_available"):
            instruction = ("Press Download and Install APK."
                           if info.get("asset_kind") == "apk" else "Press Download ZIP.")
            self.set_status(
                "Update Available\n\n"
                f"{current}\nLatest: {remote}\n\n"
                f"Tag:\n{tag}\n\nAsset:\n{asset}\n\n"
                f"{message}\n\n{instruction}"
            )
            self.download_btn.disabled = False
        else:
            self.set_status(
                "No update available.\n\n"
                f"{current}\nLatest: {remote}\n\nTag:\n{tag}"
            )

    def download_update(self, instance):
        if self._busy:
            return
        if not self.latest_info or not self.latest_info.get("update_available"):
            self.set_status("Check latest release first.")
            return
        info = self.latest_info
        if not info.get("file_url"):
            self.set_status("No compatible update asset found.")
            return
        self._set_busy(True)
        self.download_btn.disabled = True
        self.install_btn.disabled = True
        if info.get("asset_kind") == "apk":
            if not self.updater.has_native_apk_installer():
                self.set_status(
                    "Preparing your data backup for the one-time Android upgrade..."
                )
                self._work(
                    lambda: self.updater.prepare_apk_bootstrap(info),
                    lambda result: self._apk_prepared(result, bootstrap=True),
                )
                return
            self.set_status("Downloading update APK... 0%")
            def progress(percent):
                Clock.schedule_once(lambda dt: self._show_apk_progress(percent), 0)
            self._work(lambda: self.updater.download_apk(info, progress=progress),
                       self._apk_downloaded)
            return

        self.set_status("Downloading update ZIP...")
        self._work(lambda: self.updater.download(info["file_url"]), self._zip_downloaded)

    def _show_apk_progress(self, percent):
        if self._busy and self.downloaded_apk is None:
            self.status.text = f"Downloading update APK... {percent}%"

    def _zip_downloaded(self, result):
        self._set_busy(False)
        if result.get("ok"):
            self.downloaded_zip = result.get("path")
            filename = self.downloaded_zip.split("/")[-1]
            self.set_status(f"Download complete.\n\nFile:\n{filename}\n\nPress Install ZIP.",
                            show_restart=True)
            self.install_btn.disabled = False
        else:
            self.set_status("Download failed:\n\n" + result.get("error", "Unknown error"))
            self.download_btn.disabled = False

    def _apk_downloaded(self, result):
        if not result.get("ok"):
            self._set_busy(False)
            self.download_btn.disabled = False
            self.set_status("APK download failed:\n\n" + result.get("error", "Unknown error"))
            return
        self.downloaded_apk = result
        if not self._on_updater_screen():
            self._set_busy(False)
            self.install_btn.disabled = False
            self.set_status("APK downloaded and checksummed. Return to install it.", show_restart=True)
            return
        # One explicit button initiates download, verification, backup and the
        # Android confirmation dialog; no second download/visit to GitHub.
        self._prepare_apk_install()

    def _on_updater_screen(self):
        return self.manager is not None and self.manager.current == self.name

    def _prepare_apk_install(self):
        self._set_busy(True)
        self.install_btn.disabled = True
        self.set_status("Verifying APK package, signature and version, and backing up your data...")
        info, downloaded = self.latest_info, self.downloaded_apk
        self._work(lambda: self.updater.prepare_apk_install(info, downloaded),
                   self._apk_prepared)

    def _apk_prepared(self, result, bootstrap=False):
        if not result.get("ok"):
            self._set_busy(False)
            self.download_btn.disabled = False
            self.install_btn.disabled = self.downloaded_apk is None
            self.set_status("Update preparation failed:\n\n" + result.get("error", "Unknown error"))
            return
        if not self._on_updater_screen():
            self._set_busy(False)
            self.download_btn.disabled = False
            self.install_btn.disabled = self.downloaded_apk is None
            self.set_status("Ready to update. Return to App Update to continue.")
            return
        self.updater.launch_apk_install(
            self.latest_info, self.downloaded_apk,
            self._apk_install_result, bootstrap=bootstrap)

    def _apk_install_result(self, result):
        self._set_busy(False)
        # The system may be cancelled; never report installation success until
        # the next application launch reports its actual installed APK version.
        self.install_btn.disabled = self.downloaded_apk is None
        self.download_btn.disabled = False
        self.restart_btn.disabled = True
        if not result.get("ok"):
            self.set_status("Could not open Android installer:\n\n"
                            + result.get("error", "Unknown error"), show_restart=True)
        elif result.get("stage") == "permission":
            self.set_status("Allow M12 OS to install apps in Android Settings. "
                            "Return here and press Install APK / Retry. "
                            "Your verified download is retained.", show_restart=True)
        elif result.get("stage") == "bootstrap":
            self.set_status("One-time upgrade: the official APK was opened in your browser. "
                            "Confirm the download and Android Update prompt, then tap Open. "
                            "Your data backup is retained on the phone.", show_restart=True)
        elif result.get("stage") == "installer":
            self.set_status("Android installer opened. Confirm Update, then tap Open if offered. "
                            "If cancelled, select Install APK / Retry.", show_restart=True)
        else:
            self.set_status("Unknown installer response. Retry the update.", show_restart=True)

    def install_update(self, instance):
        if self._busy:
            return
        if self.latest_info and self.latest_info.get("asset_kind") == "apk":
            if self.downloaded_apk is None:
                self.set_status("Download the APK first.")
                return
            self._prepare_apk_install()
            return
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
