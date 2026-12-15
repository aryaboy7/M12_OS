"""M12-005 restart regression checks without a phone or GUI."""
import ast
import importlib.util
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]


def method(path, class_name, name, namespace):
    tree = ast.parse(path.read_text())
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == class_name)
    func = next(node for node in cls.body
                if isinstance(node, ast.FunctionDef) and node.name == name)
    exec(compile(ast.Module(body=[func], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[name]


def android_modules(platform, autoclass, schedule):
    return {
        "kivy": types.ModuleType("kivy"),
        "kivy.utils": types.SimpleNamespace(platform=platform),
        "kivy.clock": types.SimpleNamespace(
            Clock=types.SimpleNamespace(schedule_once=schedule)),
        "android": types.ModuleType("android"),
        "android.runnable": types.SimpleNamespace(run_on_ui_thread=lambda fn: fn),
        "jnius": types.SimpleNamespace(autoclass=autoclass),
    }


class RestartRegressionTests(unittest.TestCase):
    def service_method(self, fake_os):
        return method(ROOT / "utils/updater.py", "Updater", "restart_app",
                      {"os": fake_os, "log": Mock()})

    def test_android_launches_native_helper_without_exec_or_kill(self):
        execv = Mock()
        call = self.service_method(types.SimpleNamespace(execv=execv, sys=sys))
        activity = object()
        helper = Mock()
        keys = {
            "org.kivy.android.PythonActivity": types.SimpleNamespace(mActivity=activity),
            "com.m12os.m12os.M12RestartActivity": helper,
        }
        result = Mock()
        with patch.dict(sys.modules, android_modules(
                "android", keys.__getitem__, lambda fn, dt: fn(dt))):
            call(object(), on_result=result)
        helper.requestRestart.assert_called_once_with(activity)
        execv.assert_not_called()
        self.assertTrue(result.call_args.args[0])

    def test_source_only_update_missing_native_helper_keeps_app_alive(self):
        execv = Mock()
        call = self.service_method(types.SimpleNamespace(execv=execv, sys=sys))
        keys = {
            "org.kivy.android.PythonActivity": types.SimpleNamespace(mActivity=object()),
        }
        result = Mock()
        with patch.dict(sys.modules, android_modules(
                "android", keys.__getitem__, lambda fn, dt: fn(dt))):
            call(object(), on_result=result)
        execv.assert_not_called()
        self.assertFalse(result.call_args.args[0])
        self.assertIn("updated M12 OS APK", result.call_args.args[1])

    def test_desktop_preserves_exec_restart(self):
        execv = Mock()
        fake_sys = types.SimpleNamespace(executable="/usr/bin/python3",
                                         argv=["main.py", "--example"])
        call = self.service_method(types.SimpleNamespace(execv=execv, sys=fake_sys))
        with patch.dict(sys.modules, android_modules(
                "linux", Mock(), lambda fn, dt: fn(dt))):
            call(object())
        execv.assert_called_once_with("/usr/bin/python3",
                                      ["/usr/bin/python3", "main.py", "--example"])

    def test_desktop_exec_failure_reported(self):
        execv = Mock(side_effect=OSError("not found"))
        call = self.service_method(types.SimpleNamespace(execv=execv, sys=sys))
        result = Mock()
        with patch.dict(sys.modules, android_modules(
                "linux", Mock(), lambda fn, dt: fn(dt))):
            call(object(), on_result=result)
        self.assertFalse(result.call_args.args[0])

    def test_screen_blocks_double_press_and_reenables_after_failure(self):
        queue = []
        screen = types.SimpleNamespace(
            restart_btn=types.SimpleNamespace(disabled=False),
            set_status=Mock(), updater=Mock(),
        )
        start = method(ROOT / "screens/updater_screen.py", "UpdaterScreen", "restart_app",
                       {"Clock": types.SimpleNamespace(
                           schedule_once=lambda fn, dt: queue.append(fn))})
        start(screen, None)
        start(screen, None)
        self.assertTrue(screen.restart_btn.disabled)
        self.assertEqual(len(queue), 1)
        queue[0](0)
        callback = screen.updater.restart_app.call_args.kwargs["on_result"]
        callback(False, "Install the APK")
        self.assertFalse(screen.restart_btn.disabled)
        screen.set_status.assert_called_with("Install the APK", show_restart=True)

    def test_manifest_hook_adds_private_separate_process_and_preserves_other_components(self):
        spec = importlib.util.spec_from_file_location("m12_restart_hook", ROOT / "tools/p4a_hooks.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "m12os/src/main/AndroidManifest.xml"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(
                '<manifest xmlns:android="http://schemas.android.com/apk/res/android">'
                '<application></application></manifest>')
            toolchain = types.SimpleNamespace(ctx=types.SimpleNamespace(dist_dir=root))
            module.before_apk_assemble(toolchain)
            first = manifest.read_text()
            module.before_apk_assemble(toolchain)
            self.assertEqual(first, manifest.read_text())
            doc = ET.fromstring(first)
            a = "{http://schemas.android.com/apk/res/android}"
            activities = doc.findall("./application/activity")
            restart = [node for node in activities
                       if node.get(a + "name") == "com.m12os.m12os.M12RestartActivity"]
            self.assertEqual(len(restart), 1)
            self.assertEqual(restart[0].get(a + "exported"), "false")
            self.assertEqual(restart[0].get(a + "process"), ":m12_restart")
            self.assertEqual(restart[0].get(a + "taskAffinity"), "${applicationId}.restart")
            self.assertIn("M12PhotoFileProvider", first)
            self.assertIn("VoiceForegroundService", first)

    def test_native_activity_checks_old_uid_and_waits_before_relaunch(self):
        source = (ROOT / "android_src/com/m12os/m12os/M12RestartActivity.java").read_text()
        self.assertIn("source.startActivity(intent)", source)
        self.assertIn("item.uid == Process.myUid()", source)
        self.assertIn("getApplicationInfo().processName.equals(item.processName)", source)
        self.assertIn("Process.killProcess(oldPid)", source)
        self.assertIn("if (originalProcess() == null)", source)
        self.assertIn("handler.postDelayed(this, 100)", source)
        self.assertIn("getLaunchIntentForPackage(getPackageName())", source)
        self.assertIn("!hasWindowFocus()", source)
        self.assertNotIn("clearApplicationUserData", source)
        self.assertNotIn("AlarmManager", source)


if __name__ == "__main__":
    unittest.main()
