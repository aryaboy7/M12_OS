"""M12-006: APK update, data snapshot, selection and UI regression tests."""
import ast
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import ssl
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("m12_apk_backup", ROOT / "utils/apk_update_backup.py")
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)


def load_updater(fake_root):
    namespace = {"__file__": str(fake_root / "utils/updater.py"), "__name__": "test_updater"}
    modules = {
        "utils": types.ModuleType("utils"),
        "utils.logger": types.SimpleNamespace(log=Mock()),
        "utils.apk_update_backup": backup,
        "config": types.ModuleType("config"),
        "config.version": types.SimpleNamespace(VERSION="0.5.11"),
        "certifi": types.SimpleNamespace(where=lambda: ssl.get_default_verify_paths().cafile),
    }
    modules["utils"].apk_update_backup = backup
    with patch.dict(sys.modules, modules):
        exec(compile((ROOT / "utils/updater.py").read_text(), str(ROOT / "utils/updater.py"),
                     "exec"), namespace)
    return types.SimpleNamespace(**{k: v for k, v in namespace.items() if not k.startswith("__")})


def asset(tag, name, size=10):
    return {"name": name, "size": size,
            "browser_download_url": f"https://github.com/aryaboy7/M12_OS/releases/download/{tag}/{name}"}


def release_info(version="0.5.12", size=10):
    tag = "M12_OS" + version
    name = f"m12os-{version}-arm64-v8a-debug.apk"
    return {"tag_name": tag, "name": "M12 OS " + version, "assets": [
        asset(tag, "M12_OS" + version.replace(".", "_") + ".zip"),
        asset(tag, name, size),
        asset(tag, "SHA256SUMS.txt"),
    ]}


class ApkUpdaterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.u = load_updater(self.root)
        self.updater = self.u.Updater()

    def test_android_selects_apk_not_zip(self):
        info = self.u.android_asset_info(release_info(), "0.5.11", "0.5.11")
        self.assertEqual(info["asset_kind"], "apk")
        self.assertTrue(info["update_available"])
        self.assertEqual(info["asset_name"], "m12os-0.5.12-arm64-v8a-debug.apk")
        self.assertTrue(info["checksum_url"].endswith("/SHA256SUMS.txt"))

    def test_source_update_legacy_apk_can_upgrade_same_source_version(self):
        info = self.u.android_asset_info(release_info("0.5.11"), "0.5.11", "0.5.10")
        self.assertTrue(info["update_available"])
        self.assertEqual(info["installed_apk"], "0.5.10")

    def test_same_native_version_no_update_and_no_downgrade(self):
        self.assertFalse(self.u.android_asset_info(release_info("0.5.11"), "0.5.11", "0.5.11")["update_available"])
        self.assertFalse(self.u.android_asset_info(release_info("0.5.10"), "0.5.11", "0.5.10")["update_available"])

    def test_missing_apk_or_checksum_never_falls_back_to_zip(self):
        for removed in (1, 2):
            r = release_info()
            r["assets"].pop(removed)
            with self.assertRaises(ValueError):
                self.u.android_asset_info(r, "0.5.11", "0.5.11")

    def test_wrong_origin_and_duplicate_asset_rejected(self):
        r = release_info()
        r["assets"][1]["browser_download_url"] = r["assets"][1]["browser_download_url"].replace(
            "github.com", "evil.example")
        with self.assertRaises(ValueError):
            self.u.android_asset_info(r, "0.5.11", "0.5.11")
        r = release_info()
        r["assets"].append(r["assets"][1])
        with self.assertRaises(ValueError):
            self.u.android_asset_info(r, "0.5.11", "0.5.11")

    def test_stream_download_checks_size_and_sha256(self):
        data = b"simulated apk bytes"
        info = self.u.android_asset_info(release_info(size=len(data)), "0.5.11", "0.5.11")
        expected = hashlib.sha256(data).hexdigest()
        sums = (expected + "  " + info["asset_name"] + "\n").encode()
        cache = self.root / "cache"
        cache.mkdir()
        with patch.object(backup, "native_apk_version", return_value="0.5.11"), \
             patch.object(self.updater, "_apk_cache", return_value=cache), \
             patch.object(self.updater, "_open_update_url", side_effect=[io.BytesIO(sums), io.BytesIO(data)]):
            result = self.updater.download_apk(info)
        self.assertTrue(result["ok"])
        self.assertEqual(Path(result["path"]).read_bytes(), data)
        self.assertEqual(result["sha256"], expected)

    def test_bad_checksum_cannot_leave_installable_download(self):
        data = b"bad bytes"
        info = self.u.android_asset_info(release_info(size=len(data)), "0.5.11", "0.5.11")
        sums = ("0" * 64 + "  " + info["asset_name"] + "\n").encode()
        cache = self.root / "cache"
        cache.mkdir()
        with patch.object(backup, "native_apk_version", return_value="0.5.11"), \
             patch.object(self.updater, "_apk_cache", return_value=cache), \
             patch.object(self.updater, "_open_update_url", side_effect=[io.BytesIO(sums), io.BytesIO(data)]):
            result = self.updater.download_apk(info)
        self.assertFalse(result["ok"])
        self.assertEqual(list(cache.iterdir()), [])

    def test_checksum_api_digest_mismatch_stops_before_download(self):
        data = b"content"
        info = self.u.android_asset_info(release_info(size=len(data)), "0.5.11", "0.5.11")
        info["api_digest"] = "sha256:" + "0"*64
        sums = (hashlib.sha256(data).hexdigest() + "  " + info["asset_name"] + "\n").encode()
        with patch.object(backup, "native_apk_version", return_value="0.5.11"), \
             patch.object(self.updater, "_open_update_url", return_value=io.BytesIO(sums)) as network:
            result = self.updater.download_apk(info)
        self.assertFalse(result["ok"])
        self.assertEqual(network.call_count, 1)

    def test_android_never_uses_source_zip_install(self):
        modules = {"kivy": types.ModuleType("kivy"),
                   "kivy.utils": types.SimpleNamespace(platform="android")}
        with patch.dict(sys.modules, modules):
            self.assertFalse(self.updater.install_zip("old.zip")["ok"])

    def test_desktop_still_selects_zip(self):
        payload = json.dumps(release_info()).encode()
        with patch.dict(sys.modules, {"kivy": types.ModuleType("kivy"),
                                      "kivy.utils": types.SimpleNamespace(platform="linux")}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(payload)):
            result = self.updater.check()
        self.assertEqual(result["asset_kind"], "zip")
        self.assertTrue(result["asset_name"].endswith(".zip"))

    def test_failed_native_verification_stops_before_snapshot(self):
        info = self.u.android_asset_info(release_info(), "0.5.11", "0.5.11")
        cache = self.root / "cache"
        cache.mkdir()
        path = cache / info["asset_name"]
        path.write_bytes(b"apk")
        helper = Mock()
        helper.verify.side_effect = RuntimeError("Wrong signer")
        modules = {"jnius": types.SimpleNamespace(autoclass=lambda name: helper)}
        with patch.dict(sys.modules, modules), \
             patch.object(backup, "native_apk_version", return_value="0.5.11"), \
             patch.object(backup, "android_context"), \
             patch.object(backup, "prepare_snapshot") as snapshot, \
             patch.object(self.updater, "_apk_cache", return_value=cache):
            result = self.updater.prepare_apk_install(info, {"path": str(path), "version": info["version"], "sha256": "0"*64})
        self.assertFalse(result["ok"])
        snapshot.assert_not_called()

    def test_failed_snapshot_blocks_install(self):
        info = self.u.android_asset_info(release_info(), "0.5.11", "0.5.11")
        with patch.object(backup, "native_apk_version", return_value="0.5.11"), \
             patch.object(backup, "files_root", return_value=self.root), \
             patch.object(backup, "prepare_snapshot", side_effect=OSError("disk full")):
            result = self.updater.prepare_apk_bootstrap(info)
        self.assertFalse(result["ok"])


class ApkBackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.files = Path(self.tmp.name)
        self.app = self.files / "app"
        self.app.mkdir()
        for name, data in {"data/notes/note.txt": "my note",
                           "config/settings.json": '{"test":1}',
                           "config/version.py": 'VERSION="0.5.10"',
                           "backups/archive.zip": "local backup"}.items():
            path = self.app / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data)

    def test_snapshot_restores_missing_files_without_overwriting_version_or_existing_data(self):
        snap = backup.prepare_snapshot(self.app, self.files, "0.5.11")
        self.assertFalse(snap.is_relative_to(self.app))
        self.assertFalse((snap / "files/config/version.py").exists())
        shutil.rmtree(self.app)
        self.app.mkdir()
        (self.app / "config").mkdir()
        (self.app / "config/version.py").write_text('VERSION="0.5.11"')
        (self.app / "config/settings.json").write_text('{"new":2}')
        self.assertEqual(backup.restore_snapshot(self.app, self.files, "0.5.11"), 2)
        self.assertEqual((self.app / "data/notes/note.txt").read_text(), "my note")
        self.assertEqual((self.app / "backups/archive.zip").read_text(), "local backup")
        self.assertEqual((self.app / "config/settings.json").read_text(), '{"new":2}')
        self.assertEqual((self.app / "config/version.py").read_text(), 'VERSION="0.5.11"')
        self.assertTrue((snap / "completed.json").exists())
        self.assertTrue((snap / "files/data/notes/note.txt").exists())

    def test_cancelled_install_does_not_restore_or_consume_snapshot(self):
        snap = backup.prepare_snapshot(self.app, self.files, "0.5.11")
        self.assertEqual(backup.restore_snapshot(self.app, self.files, "0.5.10"), 0)
        self.assertTrue((snap.parent / "pending.json").exists())

    def test_tampered_snapshot_blocks_all_restore(self):
        snap = backup.prepare_snapshot(self.app, self.files, "0.5.11")
        (snap / "files/data/notes/note.txt").write_text("tampered")
        shutil.rmtree(self.app / "data")
        with self.assertRaises(RuntimeError):
            backup.restore_snapshot(self.app, self.files, "0.5.11")
        self.assertFalse((self.app / "data").exists())

    def test_symlink_in_user_data_blocks_update(self):
        (self.app / "data/link").symlink_to(self.files)
        with self.assertRaises(RuntimeError):
            backup.prepare_snapshot(self.app, self.files, "0.5.11")

    def test_unsafe_backup_location_rejected(self):
        with self.assertRaises(RuntimeError):
            backup.prepare_snapshot(self.app, self.app, "0.5.11")


class ApkScreenTests(unittest.TestCase):
    def setUp(self):
        tree = ast.parse((ROOT / "screens/updater_screen.py").read_text())
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef))
        self.methods = {}
        ns = {"Clock": types.SimpleNamespace(schedule_once=lambda fn, dt: fn(dt)), "VERSION": "0.5.11"}
        selected = [node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name in {
            "download_update", "_apk_downloaded", "_prepare_apk_install", "_apk_prepared",
            "_apk_install_result", "_show_apk_progress", "_set_busy", "install_update"}]
        exec(compile(ast.Module(body=selected, type_ignores=[]), "<screen methods>", "exec"), ns)
        self.screen = types.SimpleNamespace(
            _busy=False, latest_info={"asset_kind": "apk", "update_available": True, "file_url": "url"},
            downloaded_apk=None, updater=Mock(), check_btn=Mock(), download_btn=Mock(),
            install_btn=Mock(), restart_btn=Mock(), set_status=Mock(), status=Mock(),
            _work=lambda operation, complete: complete(operation()),
            _on_updater_screen=lambda: True,
        )
        for node in selected:
            setattr(self.screen, node.name, types.MethodType(ns[node.name], self.screen))

    def test_one_press_downloads_verifies_and_opens_installer(self):
        s = self.screen
        s.updater.has_native_apk_installer.return_value = True
        s.updater.download_apk.return_value = {"ok": True, "path": "file.apk"}
        s.updater.prepare_apk_install.return_value = {"ok": True}
        s.download_update(None)
        s.updater.download_apk.assert_called_once()
        s.updater.prepare_apk_install.assert_called_once()
        s.updater.launch_apk_install.assert_called_once()
        self.assertFalse(s.updater.launch_apk_install.call_args.kwargs["bootstrap"])

    def test_bootstrap_backs_up_before_opening_official_browser_asset(self):
        s = self.screen
        s.updater.has_native_apk_installer.return_value = False
        s.updater.prepare_apk_bootstrap.return_value = {"ok": True}
        s.download_update(None)
        s.updater.download_apk.assert_not_called()
        s.updater.prepare_apk_bootstrap.assert_called_once()
        self.assertTrue(s.updater.launch_apk_install.call_args.kwargs["bootstrap"])

    def test_download_failure_never_starts_installer(self):
        s = self.screen
        s.updater.has_native_apk_installer.return_value = True
        s.updater.download_apk.return_value = {"ok": False, "error": "bad checksum"}
        s.download_update(None)
        s.updater.launch_apk_install.assert_not_called()
        self.assertFalse(s.download_btn.disabled)

    def test_permission_retry_preserves_download_and_never_claims_installed(self):
        s = self.screen
        s.downloaded_apk = {"ok": True}
        s._apk_install_result({"ok": True, "stage": "permission"})
        self.assertFalse(s.install_btn.disabled)
        self.assertTrue(s.restart_btn.disabled)
        self.assertIn("Allow M12 OS", s.set_status.call_args.args[0])
        s._apk_install_result({"ok": True, "stage": "installer"})
        self.assertIn("Confirm Update", s.set_status.call_args.args[0])

    def test_no_installer_if_user_left_screen(self):
        s = self.screen
        s._on_updater_screen = lambda: False
        s._apk_downloaded({"ok": True, "path": "file.apk"})
        s.updater.launch_apk_install.assert_not_called()
        self.assertFalse(s.install_btn.disabled)


class ApkNativeTests(unittest.TestCase):
    def test_manifest_hook_scopes_provider_and_resource(self):
        spec = importlib.util.spec_from_file_location("m12_apk_hook", ROOT / "tools/p4a_hooks.py")
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "m12os/src/main/AndroidManifest.xml"
            manifest.parent.mkdir(parents=True)
            manifest.write_text('<manifest xmlns:android="http://schemas.android.com/apk/res/android"><application/></manifest>'.replace(
                "<application/>", "<application></application>"))
            hook.before_apk_assemble(types.SimpleNamespace(ctx=types.SimpleNamespace(dist_dir=root)))
            a = "{http://schemas.android.com/apk/res/android}"
            provider = next(p for p in ET.parse(manifest).findall("./application/provider")
                            if p.get(a + "name").endswith("M12UpdateFileProvider"))
            self.assertEqual(provider.get(a + "exported"), "false")
            self.assertEqual(provider.get(a + "authorities"), "${applicationId}.m12updates")
            paths = ET.parse(manifest.parent / "res/xml/m12_update_paths.xml").getroot()
            self.assertEqual(len(paths), 1)
            self.assertEqual(paths[0].tag, "cache-path")
            self.assertEqual(paths[0].get("path"), "m12_updates/")
        self.assertIn("REQUEST_INSTALL_PACKAGES", (ROOT / "buildozer.spec").read_text())

    def test_native_installer_checks_signer_and_uses_confirmation(self):
        java = (ROOT / "android_src/com/m12os/m12os/M12UpdateInstaller.java").read_text()
        for token in ("getPackageArchiveInfo", "getApkContentsSigners", "trusted.equals(signers(candidate))",
                      "versionCode(candidate) <= versionCode(installed)", "sha256(apk)",
                      "canRequestPackageInstalls()", "ACTION_MANAGE_UNKNOWN_APP_SOURCES",
                      "FLAG_GRANT_READ_URI_PERMISSION", "application/vnd.android.package-archive"):
            self.assertIn(token, java)
        self.assertNotIn("clearApplicationUserData", java)

    def test_restore_runs_before_service_imports(self):
        main = (ROOT / "main.py").read_text()
        self.assertLess(main.index("restore_on_android_startup(Path("),
                        main.index("from utils.config_manager import ConfigManager"))


if __name__ == "__main__":
    unittest.main()
