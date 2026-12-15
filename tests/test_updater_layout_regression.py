"""M12-004: regression checks without a graphics server or Android device."""
import ast
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / "screens" / "updater_screen.py"


class Widget:
    def __init__(self, **kwargs):
        self.children = []
        self.bindings = {}
        self.scroll_y = 1
        self.disabled = False
        self.__dict__.update(kwargs)

    def add_widget(self, widget):
        self.children.insert(0, widget)
        widget.parent = self

    def bind(self, **kwargs):
        self.bindings.update(kwargs)

    def unbind(self, **kwargs):
        for name, callback in kwargs.items():
            if self.bindings.get(name) == callback:
                self.bindings.pop(name)

    def setter(self, name):
        return lambda instance, value: setattr(self, name, value)

    def on_enter(self, *args):
        pass

    def on_leave(self, *args):
        pass


class FakeClock:
    def __init__(self):
        self.queue = []

    def schedule_once(self, callback, timeout):
        self.queue.append(callback)

    def flush(self):
        while self.queue:
            self.queue.pop(0)(0)


def make_screen(platform="android"):
    clock = FakeClock()
    window = Widget()
    tree = ast.parse(SOURCE.read_text())
    class_node = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "UpdaterScreen"
    )
    namespace = dict(
        Screen=Widget, BoxLayout=Widget, Button=Widget,
        Label=Widget, ScrollView=Widget, Clock=clock, Window=window,
        platform=platform, dp=lambda amount: amount * 2,
        VERSION="0.5.6", ConfigManager=object,
        Updater=lambda **kwargs: types.SimpleNamespace(),
        create_system_header=lambda **kwargs: Widget(),
        button_font=lambda: 30, text_font=lambda: 22,
        button_height=lambda: 50, padding_size=lambda: 10,
        spacing_size=lambda: 8,
    )
    exec(compile(ast.Module(body=[class_node], type_ignores=[]),
                 str(SOURCE), "exec"), namespace)
    return namespace["UpdaterScreen"](), clock, window


class UpdaterLayoutTests(unittest.TestCase):
    def test_all_actions_in_height_bound_single_scroll_view(self):
        screen, _, _ = make_screen()
        self.assertEqual(screen.root_layout.children, [screen.scroll, screen.system_header])
        self.assertEqual(screen.scroll.children, [screen.update_content])
        self.assertEqual(screen.update_content.children, [
            screen.restart_btn, screen.install_btn, screen.download_btn,
            screen.check_btn, screen.status,
        ])
        self.assertEqual(screen.scroll.size_hint, (1, 1))
        self.assertTrue(screen.scroll.do_scroll_y)
        self.assertFalse(screen.scroll.do_scroll_x)
        self.assertIsNone(screen.update_content.size_hint_y)
        screen.update_content.bindings["minimum_height"](screen.update_content, 1200)
        self.assertEqual(screen.update_content.height, 1200)
        self.assertEqual(screen.restart_btn.bindings["on_press"], screen.restart_app)

    def test_android_safe_padding_and_minimum_button_height(self):
        screen, _, _ = make_screen()
        self.assertEqual(screen.root_layout.padding[-1], 112)
        self.assertEqual(screen.update_content.padding[-1], 24)
        self.assertGreaterEqual(screen.restart_btn.height, 96)
        screen._apply_bottom_clearance(175)
        self.assertEqual(screen.root_layout.padding[-1], 191)
        screen._apply_bottom_clearance(-20)
        self.assertEqual(screen.root_layout.padding[-1], 112)

    def test_desktop_preserves_normal_padding_and_button_height(self):
        screen, clock, window = make_screen("linux")
        self.assertEqual(screen.root_layout.padding[-1], 10)
        self.assertEqual(screen.update_content.padding[-1], 0)
        self.assertEqual(screen.restart_btn.height, 50)
        screen.on_enter()
        self.assertNotIn("size", window.bindings)
        self.assertFalse(clock.queue)

    def test_success_enables_restart_and_reveals_bottom(self):
        screen, clock, _ = make_screen()
        screen.updater.install_zip = lambda path: {
            "ok": True, "files_copied": 7, "files_skipped": 0}
        screen.downloaded_zip = "update.zip"
        screen._do_install()
        clock.flush()
        self.assertFalse(screen.restart_btn.disabled)
        self.assertEqual(screen.scroll.scroll_y, 0)
        self.assertIn("Update installed.", screen.status.text)

    def test_failed_install_preserves_error_and_retry(self):
        screen, clock, _ = make_screen()
        screen.scroll.scroll_y = 0
        screen.updater.install_zip = lambda path: {"ok": False, "error": "Test error"}
        screen._do_install()
        clock.flush()
        self.assertTrue(screen.restart_btn.disabled)
        self.assertFalse(screen.install_btn.disabled)
        self.assertEqual(screen.scroll.scroll_y, 1)
        self.assertIn("Test error", screen.status.text)

    def test_latest_status_wins_over_old_scroll_callback(self):
        screen, clock, _ = make_screen()
        screen.set_status("Installed", show_restart=True)
        screen.set_status("New error")
        clock.flush()
        self.assertEqual(screen.scroll.scroll_y, 1)

    def test_fold_resize_callbacks_and_leave_ignore_stale_insets(self):
        screen, clock, window = make_screen()
        screen.on_enter()
        first = screen._insets_generation
        window.bindings["size"](window, (400, 800))
        latest = screen._insets_generation
        self.assertGreater(latest, first)
        screen._accept_android_insets(first, 999)
        self.assertEqual(screen.root_layout.padding[-1], 112)
        screen._accept_android_insets(latest, 180)
        self.assertEqual(screen.root_layout.padding[-1], 196)
        screen.on_leave()
        self.assertNotIn("size", window.bindings)
        screen._accept_android_insets(latest, 999)
        self.assertEqual(screen.root_layout.padding[-1], 196)
        clock.flush()
        self.assertEqual(screen.root_layout.padding[-1], 196)

    def test_native_inset_read_api_30_and_legacy(self):
        for sdk in (29, 35):
            with self.subTest(sdk=sdk):
                screen, clock, _ = make_screen()
                calls = []
                insets = types.SimpleNamespace(
                    getInsetsIgnoringVisibility=lambda mask: (
                        calls.append(mask) or types.SimpleNamespace(bottom=200)),
                    getStableInsetBottom=lambda: calls.append("legacy") or 200,
                )
                decor = types.SimpleNamespace(getRootWindowInsets=lambda: insets)
                native_window = types.SimpleNamespace(getDecorView=lambda: decor)
                activity = types.SimpleNamespace(getWindow=lambda: native_window)
                java_classes = {
                    "org.kivy.android.PythonActivity": types.SimpleNamespace(mActivity=activity),
                    "android.os.Build$VERSION": types.SimpleNamespace(SDK_INT=sdk),
                    "android.view.WindowInsets$Type": types.SimpleNamespace(navigationBars=lambda: 2),
                }
                modules = {
                    "android": types.ModuleType("android"),
                    "android.runnable": types.SimpleNamespace(run_on_ui_thread=lambda f: f),
                    "jnius": types.SimpleNamespace(autoclass=java_classes.__getitem__),
                }
                with patch.dict(sys.modules, modules):
                    screen.on_enter()
                    clock.flush()
                self.assertEqual(screen.root_layout.padding[-1], 216)
                self.assertEqual(calls, ["legacy"] if sdk == 29 else [2])

    def test_native_unavailable_keeps_fallback(self):
        screen, clock, _ = make_screen()
        with patch.dict(sys.modules, {"android.runnable": None, "jnius": None}):
            screen.on_enter()
            clock.flush()
        self.assertEqual(screen.root_layout.padding[-1], 112)


if __name__ == "__main__":
    unittest.main()
