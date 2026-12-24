"""Regression coverage for the exact M12 OS icon release allowlist."""
import hashlib
import importlib.util
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

MODULE = Path(__file__).resolve().parents[1] / "tools" / "release.py"
spec = importlib.util.spec_from_file_location("m12_release_icon_assets", MODULE)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)

ANDROID = {
    "assets/icons/m12os.png",
    "assets/icons/m12os_android_foreground.png",
    "assets/icons/m12os_android_background.png",
}
DESKTOP = {"assets/icons/m12os.ico", "assets/icons/m12os.icns"}
PRIVATE = {
    "assets/icons/personal_photo.png",
    "assets/photos/family.jpg",
    "assets/icons/api_key.json",
    "data/music/recognized_songs.xml",
    "config/ai_settings.json",
    "logs/private.log",
}


class IconReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tracked = {
            "main.py", "config/version.py", "data/sounds/reminder.wav",
            "data/sounds/reminder2.wav", "buildozer.spec", "requirements.txt",
            "tools/p4a_hooks.py", "tools/release.py",
        }
        self.untracked = ANDROID | DESKTOP | PRIVATE
        for name in self.tracked | self.untracked:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(
                b"[app]\nversion = 0.5.16\n" if name == "buildozer.spec"
                else ("test " + name).encode()
            )

    def choose(self, tracked=None, untracked=None):
        with patch.object(release, "REPO", self.root), patch.object(
            release, "git_paths", side_effect=[
                self.tracked if tracked is None else tracked,
                self.untracked if untracked is None else untracked,
                set(),
            ],
        ):
            return release.choose_sources()

    def test_only_exact_icon_paths_are_authorized(self):
        for name in ANDROID:
            self.assertTrue(release.runtime_file(name))
            self.assertTrue(release.build_file(name))
            self.assertTrue(release.release_file(name))
        for name in DESKTOP:
            self.assertFalse(release.runtime_file(name))
            self.assertFalse(release.build_file(name))
            self.assertTrue(release.release_file(name))
        for name in PRIVATE | {"../assets/icons/m12os.png", "/assets/icons/m12os.png"}:
            self.assertFalse(release.release_file(name))

    def test_untracked_icons_are_automatically_selected_not_personal_files(self):
        files, changes, ignored = self.choose()
        self.assertEqual(set(files), self.tracked | ANDROID | DESKTOP)
        self.assertEqual(set(changes), ANDROID | DESKTOP)
        self.assertEqual(set(ignored), PRIVATE)
        for name in ANDROID | DESKTOP:
            self.assertEqual(files[name], release.digest(self.root / name))

    def test_tracked_icons_are_selected_on_future_release(self):
        files, changes, _ = self.choose(self.tracked | ANDROID | DESKTOP, PRIVATE)
        self.assertTrue(ANDROID | DESKTOP <= set(files))
        self.assertEqual(changes, [])

    def test_missing_or_git_ignored_android_icon_stops_before_build(self):
        for name in ANDROID:
            with self.subTest(name=name):
                with self.assertRaisesRegex(release.ReleaseError, "Missing or Git-ignored.*"):
                    self.choose(untracked=self.untracked - {name})

    def test_icon_symlink_rejected(self):
        name = "assets/icons/m12os.png"
        p = self.root / name
        p.unlink()
        p.symlink_to(self.root / "assets/icons/personal_photo.png")
        with self.assertRaisesRegex(release.ReleaseError, "symlink"):
            self.choose()

    def test_stage_and_update_zip_contain_pngs_but_not_private_or_native_desktop_files(self):
        files, _, _ = self.choose()
        stage = self.root / "stage"
        with patch.object(release, "REPO", self.root):
            release.make_stage(files, stage)
        for name in ANDROID:
            self.assertEqual(release.digest(stage / name), files[name])
        for name in DESKTOP | PRIVATE:
            self.assertFalse((stage / name).exists())
        zip_path = self.root / "update.zip"
        names = set(release.make_update_zip(files, stage, zip_path))
        self.assertTrue(ANDROID <= names)
        self.assertFalse(names & (DESKTOP | PRIVATE))
        with zipfile.ZipFile(zip_path) as z:
            for name in ANDROID:
                self.assertEqual(hashlib.sha256(z.read("M12_OS/" + name)).hexdigest(), files[name])

    def verify_payload(self, files, omit=None, replace=None, extra=None):
        payload = {
            name: (self.root / name).read_bytes()
            for name in files if release.runtime_file(name) and name != omit
        }
        if replace:
            payload[replace] = b"changed"
        if extra:
            payload[extra] = b"private"
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w:gz") as tar:
            for name, raw in payload.items():
                member = tarfile.TarInfo(name)
                member.size = len(raw)
                tar.addfile(member, io.BytesIO(raw))
        apk = self.root / "fake.apk"
        with zipfile.ZipFile(apk, "w") as z:
            z.writestr("assets/private.tar", data.getvalue())
        release.verify_apk_source(apk, files, generated={})

    def test_apk_verifies_icon_hashes_and_rejects_missing_changed_or_unapproved_assets(self):
        files, _, _ = self.choose()
        self.verify_payload(files)
        for name in ANDROID:
            with self.subTest(name=name):
                with self.assertRaisesRegex(release.ReleaseError, "APK missing runtime"):
                    self.verify_payload(files, omit=name)
                with self.assertRaisesRegex(release.ReleaseError, "APK source mismatch"):
                    self.verify_payload(files, replace=name)
        for name in DESKTOP | PRIVATE:
            with self.subTest(extra=name), self.assertRaisesRegex(
                release.ReleaseError, "Unexpected APK payload files|Unsafe APK payload path"
            ):
                self.verify_payload(files, extra=name)

    def test_failed_0516_release_retries_same_version(self):
        published = [{"tagName": "M12_OS0.5.15", "isDraft": False, "isPrerelease": False}]
        self.assertEqual(release.select_release_version("0.5.16", published), "0.5.16")


if __name__ == "__main__":
    unittest.main()
