"""M12-013: isolate Windows graphics dependencies and guard release startup."""
import ctypes
from contextlib import ExitStack
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch
import subprocess

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import windows_bootstrap as bootstrap
import release_windows as builder
import release


class WindowsStartupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.package = Path(temporary.name) / "Program With Spaces"
        self.vendor = self.package / "vendor"
        self.paths = []
        self.dlls = []
        for group, filenames in bootstrap.GRAPHICS_DLLS.items():
            folder = self.vendor / "share" / group / "bin"
            folder.mkdir(parents=True)
            self.paths.append(folder.resolve())
            for name in filenames:
                dll = folder / name
                dll.write_bytes(b"mock DLL")
                self.dlls.append(dll.resolve())
        self.provider = self.vendor / "kivy/core/window/_window_sdl2.cp312-win_amd64.pyd"
        self.provider.parent.mkdir(parents=True)
        self.provider.write_bytes(b"mock module")

    def test_runtime_registers_verified_private_paths_and_retains_handles(self):
        handles = [Mock() for _ in self.paths]
        with patch.object(os, "add_dll_directory", create=True, side_effect=handles) as add, \
                patch.dict(os.environ, {"PATH": "old-path", "PYTHONHOME": "development"}), \
                patch.object(sys, "path", list(sys.path)):
            with ExitStack() as stack:
                bootstrap.initialize_runtime(self.package, stack, self.package / "app")
                self.assertEqual([c.args[0] for c in add.call_args_list], list(map(str, self.paths)))
                self.assertEqual(os.environ["PATH"].split(os.pathsep),
                                 list(map(str, reversed(self.paths))) + ["old-path"])
                self.assertNotIn("PYTHONHOME", os.environ)
                self.assertEqual(sys.path[:2], [str(self.package / "app"), str(self.vendor)])
                for attached in handles:
                    attached.close.assert_not_called()
            for attached in handles:
                attached.close.assert_called_once()

    def test_missing_dll_fails_before_changing_loader_search_paths(self):
        self.dlls[0].unlink()
        with patch.object(os, "add_dll_directory", create=True) as add:
            with ExitStack() as stack:
                with self.assertRaisesRegex(RuntimeError, "Missing bundled graphics DLL"):
                    bootstrap.register_graphics_dlls(self.package, stack)
            add.assert_not_called()

    def test_loader_failure_closes_partially_registered_handles(self):
        handle = Mock()
        with patch.object(os, "add_dll_directory", create=True,
                          side_effect=[handle, OSError("registration failed")]):
            with self.assertRaisesRegex(OSError, "registration failed"):
                with ExitStack() as stack:
                    bootstrap.register_graphics_dlls(self.package, stack)
        handle.close.assert_called_once()

    def test_headless_probes_load_real_dll_paths_and_compiled_provider(self):
        with patch.object(bootstrap, "interactive_window_station", return_value=False), \
                patch.object(os, "add_dll_directory", create=True, side_effect=lambda p: Mock()), \
                patch.object(ctypes, "WinDLL", create=True) as load, \
                patch.dict(os.environ), patch.object(sys, "path", list(sys.path)):
            bootstrap.verify_graphics(self.package)
            self.assertEqual([Path(c.args[0]) for c in load.call_args_list],
                             self.dlls + [self.provider.resolve()])

    def test_missing_compiled_provider_stops_release_probe(self):
        self.provider.unlink()
        with patch.object(os, "add_dll_directory", create=True, side_effect=lambda p: Mock()), \
                patch.object(ctypes, "WinDLL", create=True), patch.dict(os.environ), \
                patch.object(sys, "path", list(sys.path)):
            with self.assertRaisesRegex(RuntimeError, "SDL2 window provider"):
                bootstrap.verify_graphics(self.package)

    def test_native_dll_loading_error_stops_probe(self):
        with patch.object(os, "add_dll_directory", create=True, side_effect=lambda p: Mock()), \
                patch.object(ctypes, "WinDLL", create=True, side_effect=OSError("DLL not found")), \
                patch.dict(os.environ), patch.object(sys, "path", list(sys.path)):
            with self.assertRaisesRegex(OSError, "DLL not found"):
                bootstrap.verify_graphics(self.package)

    def test_interactive_probe_rejects_none_window(self):
        self.probe_interactive(None, should_fail=True)

    def test_interactive_probe_creates_and_closes_valid_window(self):
        window = Mock(width=320, height=240)
        self.probe_interactive(window)
        window.close.assert_called_once()

    def probe_interactive(self, window, should_fail=False):
        fake = {"kivy": types.ModuleType("kivy"),
                "kivy.config": types.ModuleType("kivy.config"),
                "kivy.core": types.ModuleType("kivy.core"),
                "kivy.core.window": types.ModuleType("kivy.core.window")}
        fake["kivy.config"].Config = Mock()
        fake["kivy.core.window"].Window = window
        with patch.dict(sys.modules, fake), patch.object(bootstrap, "interactive_window_station", return_value=True), \
                patch.object(os, "add_dll_directory", create=True, side_effect=lambda p: Mock()), \
                patch.object(ctypes, "WinDLL", create=True), patch.dict(os.environ), \
                patch.object(sys, "path", list(sys.path)):
            if should_fail:
                with self.assertRaisesRegex(RuntimeError, "could not initialize"):
                    bootstrap.verify_graphics(self.package)
            else:
                bootstrap.verify_graphics(self.package)

    def test_probe_cli_does_not_touch_user_data(self):
        with patch.object(bootstrap, "PACKAGE", self.package), \
                patch.object(sys, "argv", ["bootstrap.py", "--verify-graphics"]), \
                patch.dict(os.environ, {}, clear=True), \
                patch.object(bootstrap, "prepare_application") as prepare, \
                patch.object(bootstrap, "verify_graphics") as probe:
            bootstrap.main()
            probe.assert_called_once_with(self.package)
            prepare.assert_not_called()
            self.assertEqual(os.environ["KIVY_NO_FILELOG"], "1")

    def test_probe_cli_rejects_migration_option(self):
        with patch.object(sys, "argv", ["bootstrap.py", "--verify-graphics", "--prepare-only"]), \
                patch.object(bootstrap, "verify_graphics") as probe:
            with self.assertRaises(SystemExit):
                bootstrap.main()
            probe.assert_not_called()

    def test_release_probe_uses_packaged_bootstrap(self):
        exe = self.package / "Python/python.exe"
        with patch.object(builder.subprocess, "run") as run:
            builder.verify_packaged_graphics(exe, self.package, self.package, {})
        run.assert_called_once_with(
            [str(exe), "-I", "-B", str(self.package / "bootstrap.py"), "--verify-graphics"],
            cwd=self.package, env={}, check=True, stdout=sys.stderr, timeout=120)

    def test_release_rejects_failed_or_timed_out_native_probe(self):
        for exc in (subprocess.CalledProcessError(1, ["python"]), subprocess.TimeoutExpired("python", 120)):
            with self.subTest(error=type(exc).__name__), patch.object(builder.subprocess, "run", side_effect=exc):
                with self.assertRaisesRegex(builder.ReleaseError, "graphics smoke test failed"):
                    builder.verify_packaged_graphics(self.package / "Python/python.exe",
                                                       self.package, self.package, {})

    def test_release_runs_actual_bootstrap_probe_before_inno_compiler(self):
        source = Path(builder.__file__).read_text()
        self.assertIn('str(pkg / "bootstrap.py"), "--verify-graphics"', source)
        self.assertIn("check=True, stdout=sys.stderr, timeout=120", source)
        self.assertLess(source.index("verify_packaged_graphics(exe, pkg, work, smoke_env)", source.index("def build_windows")), source.index("run([iscc_path(), script]"))
        self.assertIn("traceback.print_exc(file=f)", Path(bootstrap.__file__).read_text())
        self.assertTrue(release.release_file("tools/windows_bootstrap.py"))
        self.assertFalse(release.runtime_file("tools/windows_bootstrap.py"))


if __name__ == "__main__":
    unittest.main()
