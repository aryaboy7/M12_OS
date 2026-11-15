import json
import subprocess
from datetime import datetime
from pathlib import Path

from kivy.app import App
from kivy.clock import Clock
from kivy.core.audio import SoundLoader
from kivy.utils import platform
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.label import Label
from kivy.uix.popup import Popup

from utils.logger import log
from utils.ui_scale import font, height


BASE_DIR = Path(__file__).resolve().parent.parent
from utils.data_paths import ALARMS_FILE, REMINDER_SOUND_FILE as SOUND_FILE

DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


class AlarmNotifier:
    def __init__(self, interval_seconds=30):
        self.interval_seconds = interval_seconds
        self.running = False
        self.popup_open = False
        self.sound = None

    def start(self):
        if self.running:
            return

        self.running = True

        # Do not preload reminder.wav during application startup.
        # On Linux, SoundLoader.load() can block the Kivy main thread.
        # The sound is loaded only when an alarm actually fires.
        self.sound = None

        Clock.unschedule(self.check)
        Clock.schedule_interval(self.check, self.interval_seconds)
        Clock.schedule_once(lambda dt: self.check(0), 2)

        log.info("AlarmNotifier: started")

    def stop(self):
        Clock.unschedule(self.check)
        self.running = False
        log.info("AlarmNotifier: stopped")

    def load_sound(self):
        try:
            if not SOUND_FILE.exists():
                self.sound = None
                log.warning(f"AlarmNotifier: sound file missing {SOUND_FILE}")
                return

            if platform == "macosx":
                self.sound = None
                log.info(
                    f"AlarmNotifier: macOS sound ready for afplay {SOUND_FILE}"
                )
                return

            self.sound = SoundLoader.load(str(SOUND_FILE))

            if self.sound:
                log.info(f"AlarmNotifier: SoundLoader loaded {SOUND_FILE}")
            else:
                log.warning(
                    f"AlarmNotifier: SoundLoader could not load {SOUND_FILE}"
                )

        except Exception as e:
            self.sound = None
            log.error(f"AlarmNotifier: sound load failed {e}")

    def play_sound(self):
        try:
            if not SOUND_FILE.exists():
                log.warning(f"AlarmNotifier: sound missing {SOUND_FILE}")
                print("\a", end="", flush=True)
                return

            if platform == "macosx":
                try:
                    subprocess.Popen(
                        ["afplay", str(SOUND_FILE)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL
                    )
                    log.info(
                        f"AlarmNotifier: sound played with afplay {SOUND_FILE}"
                    )
                    return
                except Exception as e:
                    log.error(f"AlarmNotifier: afplay failed {e}")

            if self.sound:
                try:
                    self.sound.stop()
                    self.sound.seek(0)
                except Exception:
                    pass

                self.sound.play()
                log.info(
                    "AlarmNotifier: sound played with cached SoundLoader"
                )
                return

            sound = SoundLoader.load(str(SOUND_FILE))

            if sound:
                self.sound = sound
                sound.play()
                log.info("AlarmNotifier: sound loaded late and played")
                return

            print("\a", end="", flush=True)
            log.warning(
                f"AlarmNotifier: no sound provider could play {SOUND_FILE}"
            )

        except Exception as e:
            log.error(f"AlarmNotifier: sound failed {e}")

    def load_alarms(self):
        if not ALARMS_FILE.exists():
            return []

        try:
            data = json.loads(
                ALARMS_FILE.read_text(encoding="utf-8")
            )
            return data if isinstance(data, list) else []
        except Exception as e:
            log.error(f"AlarmNotifier: load failed {e}")
            return []

    def save_alarms(self, alarms):
        try:
            ALARMS_FILE.parent.mkdir(parents=True, exist_ok=True)
            ALARMS_FILE.write_text(
                json.dumps(alarms, indent=4),
                encoding="utf-8"
            )
        except Exception as e:
            log.error(f"AlarmNotifier: save failed {e}")

    def should_ring_today(self, alarm, now):
        if not alarm.get("enabled", False):
            return False

        until_date = str(alarm.get("until_date", "")).strip()

        if until_date:
            try:
                until = datetime.strptime(
                    until_date,
                    "%Y-%m-%d"
                ).date()

                if now.date() > until:
                    return False
            except Exception:
                pass

        repeat_mode = alarm.get("repeat_mode", "once")
        today_name = DAY_NAMES[now.weekday()]

        if repeat_mode == "every_day":
            return True

        if repeat_mode == "days":
            days = alarm.get("days", [])
            return today_name in days

        if repeat_mode == "yearly":
            try:
                return (
                    int(alarm.get("yearly_month", 0)) == now.month
                    and int(alarm.get("yearly_day", 0)) == now.day
                )
            except (TypeError, ValueError):
                return False

        if repeat_mode == "once":
            once_date = str(alarm.get("date", "")).strip()
            if not once_date:
                # Preserve existing undated one-time alarms.
                return True
            try:
                return datetime.strptime(once_date, "%Y-%m-%d").date() == now.date()
            except ValueError:
                return False

        # Never ring an alarm with an unknown repeat mode.
        return False

    def check(self, dt):
        alarms = self.load_alarms()

        if not alarms:
            return

        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        now_hm = now.strftime("%H:%M")
        changed = False

        for alarm in alarms:
            if not self.should_ring_today(alarm, now):
                continue

            alarm_hm = (
                f"{int(alarm.get('hour', 0)):02d}:"
                f"{int(alarm.get('minute', 0)):02d}"
            )

            if alarm_hm != now_hm:
                continue

            if (
                alarm.get("last_fired_date") == today
                and alarm.get("last_fired_time") == alarm_hm
            ):
                continue

            if self.show_popup(alarm):
                alarm["last_fired_date"] = today
                alarm["last_fired_time"] = alarm_hm
                changed = True

                if alarm.get("repeat_mode", "once") == "once":
                    alarm["enabled"] = False

        if changed:
            self.save_alarms(alarms)

    def show_popup(self, alarm):
        if self.popup_open:
            return False

        app = App.get_running_app()

        if not app:
            return False

        self.popup_open = True
        self.play_sound()

        hour = int(alarm.get("hour", 0))
        minute = int(alarm.get("minute", 0))

        alarm_name = str(
            alarm.get("name", "")
        ).strip()

        display_title = alarm_name or "ALARM"

        message = (
            f"{display_title}\n\n"
            f"{hour:02d}:{minute:02d}"
        )

        box = BoxLayout(
            orientation="vertical",
            padding=height(10),
            spacing=height(8)
        )

        label = Label(
            text=message,
            font_size=font(34),
            bold=True,
            halign="center",
            valign="middle"
        )
        label.bind(
            size=lambda inst, val: setattr(
                inst,
                "text_size",
                (val[0] - height(20), val[1])
            )
        )

        box.add_widget(label)

        popup = Popup(
            title=alarm_name or "Alarm Clock",
            content=box,
            size_hint=(0.90, 0.70),
            auto_dismiss=False
        )

        dismiss_btn = Button(
            text="Dismiss",
            font_size=font(28),
            size_hint=(1, 0.22),
            background_normal="",
            background_color=(0.12, 0.20, 0.35, 1)
        )

        def close_popup(instance):
            self.popup_open = False
            popup.dismiss()

        dismiss_btn.bind(on_press=close_popup)
        box.add_widget(dismiss_btn)

        popup.open()

        log.info(
            "AlarmNotifier: popup shown "
            f"name={alarm_name or '(none)'} "
            f"time={hour:02d}:{minute:02d}"
        )
        return True