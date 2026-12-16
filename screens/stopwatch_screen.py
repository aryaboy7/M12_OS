from kivy.clock import Clock
from kivy.core.text import Label as CoreLabel
from kivy.uix.screenmanager import Screen
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.label import Label
from kivy.utils import platform

from utils.logger import log
from utils.stopwatch import Stopwatch, format_stopwatch
from utils.system_header import create_system_header
from utils.ui_scale import (
    device_profile,
    button_font,
    text_font,
    clock_time_font,
    padding_size,
    spacing_size,
)


def stopwatch_time_font():
    profile = device_profile()

    if profile == "phone":
        return 118
    if profile == "tablet":
        return 86
    if profile == "m12":
        return 68

    return clock_time_font()


class StopwatchScreen(Screen):

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

        self._watch = Stopwatch.for_android() if platform == "android" else Stopwatch()

        root = BoxLayout(
            orientation="vertical",
            spacing=spacing_size(),
            padding=padding_size(),
        )

        self.system_header = create_system_header(
            title="Stopwatch",
            back_callback=self.go_back,
            status_provider=self.get_system_status_text,
            ai_active=False,
        )
        root.add_widget(self.system_header)

        self.time_label = Label(
            text=format_stopwatch(self.elapsed),
            font_size=stopwatch_time_font(),
            bold=True,
            size_hint=(1, 0.62),
            halign="center",
            valign="middle",
        )
        self.time_label.bind(width=self._fit_time)
        root.add_widget(self.time_label)

        controls = BoxLayout(
            spacing=spacing_size(),
            size_hint=(1, 0.23),
        )

        self.start_btn = Button(
            text="Stop" if self.running else "Start",
            font_size=button_font(),
            background_normal="",
            background_color=(0.12, 0.20, 0.35, 1),
        )
        self.start_btn.bind(on_press=self.start_stop)

        reset_btn = Button(
            text="Reset",
            font_size=button_font(),
            background_normal="",
            background_color=(0.10, 0.15, 0.25, 1),
        )
        reset_btn.bind(on_press=self.reset)

        controls.add_widget(self.start_btn)
        controls.add_widget(reset_btn)

        root.add_widget(controls)

        self.info_label = Label(
            text="Stopwatch",
            font_size=text_font(),
            size_hint=(1, 0.10),
            halign="center",
            valign="middle",
        )
        root.add_widget(self.info_label)

        self.add_widget(root)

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

    def on_enter(self):
        log.info("Stopwatch: opened")
        self.resume_display()

    def resume_display(self):
        """Refresh after unlock without starting or stopping the stopwatch."""
        Clock.unschedule(self.update)
        self.start_btn.text = "Stop" if self.running else "Start"
        Clock.schedule_interval(self.update, 0.05)
        self.update(0)

    def on_leave(self):
        Clock.unschedule(self.update)

    @property
    def running(self):
        return self._watch.running

    @property
    def elapsed(self):
        return self._watch.elapsed

    def _fit_time(self, *_):
        # Measure once on resize or when hours appear. Stable sizing avoids
        # a jump on every tick and keeps three-digit hours visible too.
        label = self.time_label
        size = stopwatch_time_font()
        sample = "".join("8" if ch.isdigit() else ch for ch in label.text)
        metrics = CoreLabel(font_name=label.font_name, font_size=size, bold=label.bold)
        width, _ = metrics.get_extents(sample)
        label.font_size = max(1, min(size, int(size * label.width * 0.96 / max(1, width))))

    def update(self, dt):
        text = format_stopwatch(self.elapsed)
        changed_length = len(text) != len(self.time_label.text)
        self.time_label.text = text
        if changed_length:
            self._fit_time()

    def start_stopwatch(self, instance=None):
        self._watch.start()
        self.start_btn.text = "Stop"
        self.update(0)
        log.info("Stopwatch: started")

    def stop_stopwatch(self, instance=None):
        self._watch.pause()
        self.start_btn.text = "Start"
        self.update(0)
        log.info("Stopwatch: stopped")

    def start_stop(self, instance):
        if self.running:
            self.stop_stopwatch()
        else:
            self.start_stopwatch()

    def reset(self, instance):
        self._watch.reset()
        self.start_btn.text = "Start"
        self.update(0)
        log.info("Stopwatch: reset")

    def go_back(self, instance=None):
        self.manager.current = "clock"
