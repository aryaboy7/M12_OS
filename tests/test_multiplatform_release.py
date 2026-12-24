"""Regression coverage; runs without native hosts or credentials."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import release
import release_macos as mac
import release_snapshot as snapshot
import remote_builder as remote
import release_android as android
import release_windows as windows


class MultiplatformTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_all_four_required_for_publish(self):
        self.assertEqual(release.selected_platforms(None, False), release.PLATFORMS)
        with self.assertRaises(release.ReleaseError):
            release.selected_platforms("linux,android", False)
        self.assertEqual(release.selected_platforms("android,linux", True), ("linux", "android"))
        with self.assertRaises(release.ReleaseError):
            release.selected_platforms("linux,linux", True)

    def test_approved_release_sources_not_android_payload(self):
        for name in snapshot.REMOTE_TOOLS | {"tools/remote_builder.py", "tools/release_android.py",
                                              "tools/release_linux.py", "utils/macos_aec_bridge.swift"}:
            self.assertTrue(release.release_file(name), name)
            self.assertFalse(release.build_file(name), name)
            self.assertFalse(release.runtime_file(name), name)

    def test_snapshot_excludes_personal_and_git_files(self):
        files = {}
        for n in snapshot.REMOTE_TOOLS | {"main.py", "config/ai_settings.json",
                                          "data/memory/permanent.json", ".git/config"}:
            f = self.write(self.root / n, n.encode())
            files[n] = snapshot.digest(f)
        out = self.root / "source.zip"
        result = snapshot.create_snapshot(self.root, files, "0.5.18", out,
                                          lambda n: n in snapshot.REMOTE_TOOLS or release.runtime_file(n))
        with zipfile.ZipFile(out) as z:
            self.assertEqual(set(z.namelist()), snapshot.REMOTE_TOOLS | {"main.py", snapshot.MANIFEST})
        self.assertEqual(result["version"], "0.5.18")
        self.write(self.root / "main.py", b"modified after approval")
        with self.assertRaisesRegex(ValueError, "input mismatch"):
            snapshot.create_snapshot(self.root, files, "0.5.18", out, lambda n: n in result["files"])

    def test_receipt_binds_native_artifact_to_source_version(self):
        name = remote.expected_artifact("macos", "0.5.18")
        artifact = b"test binary" * 200
        h = hashlib.sha256(artifact).hexdigest()
        receipt = {"platform": "macos", "version": "0.5.18", "source_sha256": "a"*64,
                   "artifact": name, "sha256": h}
        result = self.root / "result.zip"
        with zipfile.ZipFile(result, "w") as z:
            z.writestr(name, artifact)
            z.writestr("receipt.json", json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, "receipt mismatch"):
            remote.receive_result(result, "macos", "0.5.18", "b"*64, self.root)
        self.assertEqual(remote.receive_result(result, "macos", "0.5.18", "a"*64, self.root).read_bytes(), artifact)

    def test_invalid_host_and_agent_forwarding(self):
        with self.assertRaises(ValueError):
            remote.target_for("macos", "host; rm")
        with patch.object(remote.shutil, "which", return_value="/usr/bin/ssh"):
            command = remote.ssh_command("macos", "m12-mac", "print(1)")
        self.assertIn("ForwardAgent=no", command)
        self.assertIn("StrictHostKeyChecking=yes", command)
        self.assertIn("BatchMode=yes", command)
        compile(remote.REMOTE_PROGRAM, "remote_builder", "exec")

    def test_unavailable_native_host_stops_before_version_bump(self):
        with patch.object(release, "REPO", self.root), patch.object(release.sys, "argv", ["release.py"]), \
             patch.object(release.shutil, "which", return_value=True), \
             patch.object(release, "read_version", return_value=("0.5.17", {})), \
             patch.object(release, "list_releases", return_value=[{"tagName":"M12_OS0.5.17","isDraft":False,"isPrerelease":False}]), \
             patch.object(release, "remote_preflight", return_value=("branch","head")), \
             patch.object(remote, "preflight", side_effect=ValueError("runner unavailable")), \
             patch.object(release, "set_version") as bump, patch.object(release.os, "chdir"):
            (self.root / ".git").mkdir()
            with self.assertRaisesRegex(ValueError, "runner unavailable"):
                release.main()
            bump.assert_not_called()

    def test_android_build_still_calls_original_verification(self):
        stage = self.root / "stage"
        self.write(stage / "bin/a.apk", b"apk")
        output = self.root / "output"
        output.mkdir()
        from types import SimpleNamespace
        from unittest.mock import Mock
        verify = Mock()
        api = SimpleNamespace(run=Mock(), require=release.require, verify_apk=verify)
        apk = android.build_android(api, stage, output, "0.5.18",
                                   {"app":{"android.minapi":24}}, {}, {}, self.root, {})
        self.assertEqual(apk.read_bytes(), b"apk")
        verify.assert_called_once_with(apk, "0.5.18", self.root, {}, {}, 24, {})

    def test_windows_installer_keeps_user_data_outside_program(self):
        pkg = self.root / "package"
        script = windows.installer_text("0.5.18", pkg, pkg / "m12os.ico", self.root,
                                        pkg / "Python/python.exe")
        self.assertIn("PrivilegesRequired=lowest", script)
        self.assertIn(r"DefaultDirName={localappdata}\M12 OS Production\Program", script)
        self.assertNotIn("UserData", script)
        self.assertNotIn("\x08", script)
        self.assertIn("M12_OS-0.5.18-windows-x64", script)

    def test_macho_id_and_dependency_relocated_before_signing(self):
        app = self.root / "M12 OS.app"
        ph = app / "Contents/Resources/Python"
        old = self.root / "managed-python" / "cpython"
        lib = self.write(ph / "lib/libpython3.12.dylib", b"\xcf\xfa\xed\xfe" + b"\0"*32)
        image = self.write(ph / "lib/extension.so", b"\xcf\xfa\xed\xfe" + b"\0"*32)
        old_lib = str(old / "lib/libpython3.12.dylib")
        records = [("LC_ID_DYLIB", old_lib), ("LC_LOAD_DYLIB", "/usr/lib/libSystem.B.dylib")]
        self.assertEqual(mac.relocation_arguments(lib, records, app, ph, old, {}),
                         ["-id", "@rpath/libpython3.12.dylib"])
        records = [("LC_LOAD_DYLIB", old_lib), ("LC_RPATH", str(old / "lib")),
                   ("LC_LOAD_DYLIB", "/usr/lib/libSystem.B.dylib")]
        self.assertEqual(mac.relocation_arguments(image, records, app, ph, old, {}),
                         ["-change", old_lib, "@loader_path/libpython3.12.dylib",
                          "-rpath", str(old / "lib"), "@loader_path/."])
        with self.assertRaisesRegex(mac.ReleaseError, "Nonportable"):
            mac.relocation_arguments(image, [("LC_LOAD_DYLIB","/opt/homebrew/lib/private.dylib")],
                                     app, ph, old, {})

    def wheel_fixture(self):
        app = self.root / "M12 OS.app"
        ph = app / "Contents/Resources/Python"
        old = self.root / "managed-python" / "cpython"
        vendor = app / "Contents/Resources/vendor/PIL/.dylibs"
        image = self.write(vendor / "libharfbuzz.0.dylib", b"\xcf\xfa\xed\xfe" + b"\0"*32)
        other = self.write(vendor / "libfreetype.6.dylib", b"\xcf\xfa\xed\xfe" + b"\0"*32)
        stale = "/Users/runner/work/Pillow/Pillow/build/deps/darwin/lib"
        return app, ph, old, image, other, stale

    def test_pillow_stale_ci_rpath_removed_without_changing_delocated_load(self):
        app, ph, old, image, other, stale = self.wheel_fixture()
        records = [("LC_RPATH", stale), ("LC_LOAD_DYLIB", "@loader_path/" + other.name),
                   ("LC_LOAD_DYLIB", "/usr/lib/libSystem.B.dylib")]
        self.assertEqual(mac.relocation_arguments(image, records, app, ph, old, {}),
                         ["-delete_rpath", stale])

    def test_stale_wheel_rpath_rewrites_exact_match_dependency(self):
        app, ph, old, image, other, stale = self.wheel_fixture()
        records = [("LC_RPATH", stale), ("LC_LOAD_DYLIB", "@rpath/" + other.name)]
        ids = {stale + "/" + other.name: {other}}
        self.assertEqual(mac.relocation_arguments(image, records, app, ph, old, ids),
                         ["-delete_rpath", stale, "-change", "@rpath/" + other.name,
                          "@loader_path/" + other.name])
        # Same basename alone is never assumed to be the correct dependency.
        with self.assertRaisesRegex(mac.ReleaseError, "unresolved or ambiguous"):
            mac.relocation_arguments(image, records, app, ph, old, {})
        duplicate = self.write(app / "Contents/Resources/vendor/other" / other.name,
                               b"\xcf\xfa\xed\xfe" + b"\0"*32)
        with self.assertRaisesRegex(mac.ReleaseError, "unresolved or ambiguous"):
            mac.relocation_arguments(image, records, app, ph, old,
                                     {"@rpath/" + other.name: {other, duplicate}})

    def test_stale_wheel_rpath_retains_valid_bundle_or_system_rpath(self):
        app, ph, old, image, other, stale = self.wheel_fixture()
        records = [("LC_RPATH", stale), ("LC_RPATH", "@loader_path"),
                   ("LC_LOAD_DYLIB", "@rpath/" + other.name)]
        self.assertEqual(mac.relocation_arguments(image, records, app, ph, old, {}),
                         ["-delete_rpath", stale])
        records = [("LC_RPATH", stale), ("LC_RPATH", "/usr/lib/swift"),
                   ("LC_LOAD_DYLIB", "@rpath/libswiftCore.dylib")]
        self.assertEqual(mac.relocation_arguments(image, records, app, ph, old, {}),
                         ["-delete_rpath", stale])

    def test_stale_rpath_does_not_allow_external_dependencies_or_nonwheel_rpaths(self):
        app, ph, old, image, other, stale = self.wheel_fixture()
        with self.assertRaisesRegex(mac.ReleaseError, "Nonportable native library dependency"):
            mac.relocation_arguments(image, [("LC_RPATH", stale),
                ("LC_LOAD_DYLIB", "/opt/homebrew/lib/private.dylib")], app, ph, old, {})
        native = self.write(ph / "lib/extension.so", b"\xcf\xfa\xed\xfe" + b"\0"*32)
        with self.assertRaisesRegex(mac.ReleaseError, "Nonportable native library search path"):
            mac.relocation_arguments(native, [("LC_RPATH", stale)], app, ph, old, {})

    def test_relocation_does_not_modify_any_binary_if_plan_rejects_dependency(self):
        from unittest.mock import Mock
        app, ph, old, image, other, stale = self.wheel_fixture()
        def commands(args, **kwargs):
            return ("Load command 0\n  cmd LC_RPATH\n path " + stale + " (offset 12)\n"
                    if args[-1] == image else
                    "Load command 1\n cmd LC_LOAD_DYLIB\n name /outside/private.dylib (offset 24)\n")
        with patch.object(mac, "run", side_effect=commands) as call:
            with self.assertRaisesRegex(mac.ReleaseError, "Nonportable"):
                mac.relocate_bundle_libraries(app, ph, old, {})
        self.assertTrue(all(c.args[0][0] == "otool" for c in call.call_args_list))

    def test_macho_parse_does_not_confuse_own_id_and_load(self):
        sample = """Load command 0
          cmd LC_ID_DYLIB
         name /build/libpython3.12.dylib (offset 24)
        Load command 1
          cmd LC_LOAD_DYLIB
         name /usr/lib/libSystem.B.dylib (offset 24)
        Load command 2
          cmd LC_RPATH
         path /build/lib (offset 12)
        """
        self.assertEqual(mac.macho_load_commands(sample + sample), [
            ("LC_ID_DYLIB", "/build/libpython3.12.dylib"),
            ("LC_LOAD_DYLIB", "/usr/lib/libSystem.B.dylib"), ("LC_RPATH", "/build/lib")])

    def test_mac_relocation_precedes_signature_and_hides_original_runtime(self):
        src = (TOOLS / "release_macos.py").read_text()
        build = src.split("def build_mac(", 1)[1]
        self.assertLess(build.index("relocate_bundle_libraries("), build.index("sign_bundle("))
        self.assertLess(build.index("managed-python-disabled"), build.index("--smoke-test"))


if __name__ == "__main__":
    unittest.main()
