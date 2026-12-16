"""Headless release pipeline regression tests (no GitHub or real APK build)."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

MODULE = Path(__file__).resolve().parents[1] / "tools" / "release.py"
spec = importlib.util.spec_from_file_location("m12_release_workflow", MODULE)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
REAL_EXPECTED_BUILDOZER_FILES = release.expected_buildozer_files


class ReleaseWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.generated_data = b"# simulated installed Buildozer sitecustomize.py\n"
        self.generated_hashes = {"sitecustomize.py": hashlib.sha256(self.generated_data).hexdigest()}
        generated = patch.object(release, "expected_buildozer_files", return_value=self.generated_hashes)
        generated.start()
        self.addCleanup(generated.stop)
        self.root = Path(self.tmp.name)
        self.files = {
            "main.py": b"print('M12')\n",
            "config/version.py": b'VERSION = "1.2.3"\n',
            "screens/ai_screen.py": b"# code\n",
            "services/photo_attachment.py": b"# photos\n",
            "data/sounds/reminder.wav": b"sound",
            "data/sounds/reminder2.wav": b"sound 2",
            "buildozer.spec": b"[app]\nversion = 1.2.3\npackage.name = m12os\n"
                              b"package.domain = com.m12os\nandroid.api = 35\n",
            "requirements.txt": b"kivy\n",
            "tools/p4a_hooks.py": b"# native build hook\n",
            "tools/release.py": b"# local release script\n",
            "tests/test_sample.py": b"# test\n",
        }
        for name, data in self.files.items():
            p = self.root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        self.hashes = {name: hashlib.sha256(data).hexdigest()
                       for name, data in self.files.items()}

    def test_only_known_runtime_sources(self):
        for name in ("config/settings.json", "config/ai_settings.json",
                     "data/music/recognized_songs.xml", "data/memory/permanent.json",
                     "data/backups/archive.zip", "data/drawings/Test.drw",
                     "logs/app.log", "backups/x.zip", "tools/release.py",
                     ".venv/file.py", "../main.py", "/main.py",
                     "services/__pycache__/foo.py", "services/foo.json"):
            with self.subTest(name=name):
                self.assertFalse(release.runtime_file(name))
        for name in ("main.py", "config/version.py", "screens/updater_screen.py",
                     "data/sounds/reminder.wav", "services/skills/music.py"):
            self.assertTrue(release.runtime_file(name))

    @staticmethod
    def published(ver):
        return {"tagName": "M12_OS" + ver, "isDraft": False, "isPrerelease": False}

    def test_automatic_increment_after_publish(self):
        self.assertEqual(release.select_release_version("0.5.6", [self.published("0.5.6")]), "0.5.7")
        self.assertEqual(release.select_release_version("0.5.99", [self.published("0.5.99")]), "0.6.0")

    def test_retry_uses_same_unpublished_candidate(self):
        self.assertEqual(release.select_release_version("0.5.6", [self.published("0.5.5")]), "0.5.6")
        self.assertEqual(release.select_release_version("0.5.7", [self.published("0.5.6")]), "0.5.7")

    def test_stale_local_source_refused(self):
        with self.assertRaises(release.ReleaseError):
            release.select_release_version("0.5.5", [self.published("0.5.6")])

    def test_explicit_version_override(self):
        self.assertEqual(release.select_release_version("0.5.6", [self.published("0.5.5")],
                                                       requested="0.6.0"), "0.6.0")
        with self.assertRaises(release.ReleaseError):
            release.select_release_version("0.5.6", [self.published("0.5.6")], requested="0.5.6")

    def test_draft_is_not_considered_published(self):
        draft = dict(self.published("0.5.6"), isDraft=True)
        self.assertEqual(release.select_release_version("0.5.6", [draft, self.published("0.5.5")]),
                         "0.5.6")
        # remote_preflight separately refuses a draft with this tag.

    def test_versions_read_and_compared(self):
        self.assertEqual(release.read_version(self.root)[0], "1.2.3")
        p = self.root / "buildozer.spec"
        p.write_text(p.read_text().replace("1.2.3", "1.2.4"))
        with self.assertRaises(release.ReleaseError):
            release.read_version(self.root)

    def test_version_bump_changes_both_files(self):
        release.set_version(self.root, "1.2.3", "1.2.4")
        self.assertEqual(release.read_version(self.root)[0], "1.2.4")
        self.assertEqual(release.expected_version_code("0.5.6", 24), 1024506)
        with self.assertRaises(release.ReleaseError):
            release.set_version(self.root, "1.2.4", "1.2.3")

    def test_known_good_native_cache_only(self):
        platform = self.root / ".buildozer/android/platform"
        (platform / "python-for-android").mkdir(parents=True)
        dist = platform / "build-arm64-v8a/dists/m12os"
        dist.mkdir(parents=True)
        (dist / "dist_info.json").write_text(json.dumps({
            "archs": ["arm64-v8a"], "ndk_api": 24, "bootstrap": "sdl2",
            "recipes": ["python3", "kivy", "pyjnius", "openai", "httpx2", "jiter", "websockets"]
        }))
        with patch.object(release, "run", return_value=release.TESTED_P4A_REVISION + "abcdef"):
            self.assertEqual(release.find_native_cache(self.root), platform.resolve())
        with patch.object(release, "run", return_value="unverified"), self.assertRaises(release.ReleaseError):
            release.find_native_cache(self.root)

    def test_stage_uses_only_platform_cache_not_old_app(self):
        platform = self.root / ".buildozer/android/platform"
        platform.mkdir(parents=True)
        (platform.parent / "app").mkdir()
        (platform.parent / "app/private.json").write_text("private data")
        stage = self.root / "stage"
        with patch.object(release, "REPO", self.root):
            release.make_stage(self.hashes, stage)
        release.attach_native_cache(stage, platform)
        self.assertTrue((stage / ".buildozer/android/platform").is_symlink())
        self.assertEqual((stage / ".buildozer/android/platform").resolve(), platform.resolve())
        self.assertFalse((stage / ".buildozer/android/app").exists())
        self.assertIn("p4a.source_dir = " + str(platform / "python-for-android"),
                      (stage / "buildozer.spec").read_text())
        self.assertNotIn("p4a.source_dir", (self.root / "buildozer.spec").read_text())

    def test_clean_stage_preserves_repo_and_excludes_test_release_script(self):
        stage = self.root / "stage"
        with patch.object(release, "REPO", self.root):
            release.make_stage(self.hashes, stage)
        self.assertIn("android.skip_update = True", (stage / "buildozer.spec").read_text())
        self.assertEqual((self.root / "buildozer.spec").read_bytes(), self.files["buildozer.spec"])
        self.assertFalse((stage / "tests").exists())
        self.assertFalse((stage / "tools/release.py").exists())

    def test_app_update_zip_is_cumulative_and_safe(self):
        stage = self.root / "stage"
        with patch.object(release, "REPO", self.root):
            release.make_stage(self.hashes, stage)
        out = self.root / "M12_OS1_2_3.zip"
        names = release.make_update_zip(self.hashes, stage, out)
        with zipfile.ZipFile(out) as z:
            self.assertEqual(set(z.namelist()), {"M12_OS/" + n for n in names})
            self.assertIn("M12_OS/services/photo_attachment.py", z.namelist())
            self.assertNotIn("M12_OS/data/sounds/reminder.wav", z.namelist())
            self.assertNotIn("M12_OS/buildozer.spec", z.namelist())
            self.assertNotIn("M12_OS/tools/release.py", z.namelist())
            self.assertNotIn("M12_OS/tests/test_sample.py", z.namelist())

    def make_apk(self, extra=None, omit=()):
        files = {n: b for n, b in self.files.items()
                 if release.runtime_file(n) and n not in omit}
        files["sitecustomize.py"] = self.generated_data
        files["p4a_env_vars.txt"] = (b"P4A_IS_WINDOWED=True\nKIVY_ORIENTATION=portrait\n"
                                    b"P4A_NUMERIC_VERSION=1024123\nP4A_MINSDK=24\n")
        files.update(extra or {})
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, payload in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
        apk = self.root / "test.apk"
        with zipfile.ZipFile(apk, "w") as z:
            z.writestr("assets/private.tar", buf.getvalue())
        return apk

    def test_apk_expected_files_and_generated_p4a_env_pass(self):
        release.verify_apk_source(self.make_apk(), self.hashes)

    def test_buildozer_generated_startup_file_verified_byte_for_byte(self):
        release.verify_apk_source(self.make_apk(), self.hashes)
        with self.assertRaises(release.ReleaseError):
            release.verify_apk_source(
                self.make_apk({"sitecustomize.py": b"# altered startup code"}), self.hashes)

    def test_startup_reference_resolved_from_installed_package(self):
        template = self.root / "installed" / "buildozer" / "sitecustomize.py"
        template.parent.mkdir(parents=True)
        template.write_bytes(self.generated_data)
        with patch.object(release.importlib.util, "find_spec",
                          return_value=type("Spec", (), {"origin": str(template.parent / "__init__.py")})()):
            self.assertEqual(REAL_EXPECTED_BUILDOZER_FILES(), self.generated_hashes)

    def test_apk_personal_data_rejected(self):
        for name in ("data/memory/permanent.json", "config/api_keys.json",
                     "logs/app.log", "other-private-file.txt", "../escaped.txt"):
            with self.subTest(name=name), self.assertRaises(release.ReleaseError):
                release.verify_apk_source(self.make_apk({name: b"private"}), self.hashes)

    def test_apk_changed_or_missing_code_rejected(self):
        with self.assertRaises(release.ReleaseError):
            release.verify_apk_source(self.make_apk({"main.py": b"changed"}), self.hashes)
        with self.assertRaises(release.ReleaseError):
            release.verify_apk_source(self.make_apk(omit=["main.py"]), self.hashes)

    def test_p4a_env_unknown_key_rejected(self):
        apk = self.make_apk({"p4a_env_vars.txt": b"SECRET=not-allowed\n"})
        with self.assertRaises(release.ReleaseError):
            release.verify_apk_source(apk, self.hashes)

    def test_native_restart_manifest_and_dex_required(self):
        manifest = (
            '  E: application (line=1)\n'
            '    E: activity (line=2)\n'
            '      A: android:name(0x01010003)="com.m12os.m12os.M12RestartActivity"\n'
            '      A: android:exported(0x01010010)=(type 0x12)0x0\n'
            '      A: android:process(0x01010011)=":m12_restart"\n'
            '      A: android:taskAffinity(0x01010012)="com.m12os.m12os.restart"\n'
        )
        apk = self.make_apk()
        with self.assertRaises(release.ReleaseError):
            release.verify_restart_component(apk, manifest)  # class missing
        with zipfile.ZipFile(apk, "a") as z:
            z.writestr("classes2.dex", b"simulated DEX Lcom/m12os/m12os/M12RestartActivity;")
        release.verify_restart_component(apk, manifest)
        for invalid in (manifest.replace("0x12)0x0", "0x12)0xffffffff"),
                        manifest.replace(":m12_restart", "main"),
                        manifest.replace("com.m12os.m12os.restart", "com.m12os.m12os"),
                        manifest.replace("M12RestartActivity", "MissingActivity")):
            with self.subTest(manifest=invalid), self.assertRaises(release.ReleaseError):
                release.verify_restart_component(apk, invalid)

    def test_native_apk_installer_private_provider_permission_and_dex(self):
        manifest = (
            '  E: uses-permission (line=1)\n'
            '    A: android:name(0x01010003)="android.permission.REQUEST_INSTALL_PACKAGES"\n'
            '  E: application (line=2)\n'
            '    E: provider (line=3)\n'
            '      A: android:name(0x01010003)="com.m12os.m12os.M12UpdateFileProvider"\n'
            '      A: android:exported(0x01010010)=(type 0x12)0x0\n'
            '      A: android:authorities(0x01010018)="com.m12os.m12os.m12updates"\n'
            '      A: android:grantUriPermissions(0x0101001b)=(type 0x12)0xffffffff\n'
        )
        paths = 'E: paths (line=1)\n  E: cache-path (line=2)\n    A: path="m12_updates/"\n'
        apk = self.make_apk()
        with self.assertRaises(release.ReleaseError):
            release.verify_update_installer(apk, manifest, paths)
        with zipfile.ZipFile(apk, "a") as z:
            z.writestr("classes.dex", b"Lcom/m12os/m12os/M12UpdateInstaller; Lcom/m12os/m12os/M12UpdateFileProvider;")
        release.verify_update_installer(apk, manifest, paths)
        for invalid in (
            manifest.replace("REQUEST_INSTALL_PACKAGES", "WRONG_PERMISSION"),
            manifest.replace("0x12)0x0\n", "0x12)0xffffffff\n"),
            manifest.replace("m12updates", "m12photos"),
        ):
            with self.assertRaises(release.ReleaseError):
                release.verify_update_installer(apk, invalid, paths)
        with self.assertRaises(release.ReleaseError):
            release.verify_update_installer(apk, manifest, paths.replace("m12_updates/", "/"))

    def test_wrong_signer_rejected(self):
        badging = "package: name='com.m12os.m12os' versionCode='102410203' versionName='1.2.3'\nnative-code: 'arm64-v8a'"
        cert = "Signer #1 certificate SHA-256 digest: " + "0" * 64
        with patch.object(release, "run", side_effect=[badging, cert]), self.assertRaises(release.ReleaseError):
            release.verify_apk(self.make_apk(), "1.2.3", self.root, self.hashes, {})

    def test_correct_signer_passes(self):
        badging = "package: name='com.m12os.m12os' versionCode='102410203' versionName='1.2.3'\nnative-code: 'arm64-v8a'"
        cert = "Signer #1 certificate SHA-256 digest: " + release.SIGNER_SHA256
        with patch.object(release, "run", side_effect=[badging, cert]):
            release.verify_apk(self.make_apk(), "1.2.3", self.root, self.hashes, {})

    def test_modified_source_refuses_release(self):
        (self.root / "main.py").write_text("changed")
        with patch.object(release, "REPO", self.root), self.assertRaises(release.ReleaseError):
            release.verify_snapshot(self.hashes)

    def test_refuses_private_tracked_file(self):
        with patch.object(release, "git_paths", side_effect=[
                set(self.files) | {"data/memory/permanent.json"}, set()]), \
                self.assertRaises(release.ReleaseError):
            release.choose_sources()

    def test_no_overwrite_existing_release(self):
        def fake_git(*args):
            if args[:2] == ("remote", "get-url"):
                return "https://github.com/aryaboy7/M12_OS.git"
            if args[0] == "branch":
                return "single-voice-architecture"
            if args[0] == "rev-parse":
                return "abc"
            if args[0] == "ls-remote":
                return "abc refs/heads/single-voice-architecture" if "refs/heads/" in args[-1] else ""
            return ""
        with patch.object(release, "git", side_effect=fake_git), patch.object(release, "run"), \
             patch.object(release, "gh", return_value=json.dumps([
                 {"tagName": "M12_OS1.2.3", "isDraft": True, "isPrerelease": False}
             ])), self.assertRaises(release.ReleaseError):
            release.remote_preflight("M12_OS1.2.3", "1.2.3")


if __name__ == "__main__":
    unittest.main()
