"""Desktop updates must leave user files out of source rollback ZIPs."""
from pathlib import Path
import stat
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
import zipfile

from test_apk_update_regression import load_updater


class DesktopUpdatePrivacyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "app"
        self.root.mkdir()
        self.updater = load_updater(self.root).Updater()

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_rollback_is_only_application_code(self):
        code = {
            "main.py", "config/version.py", "screens/home.kv", "services/clock.py",
            "services/skills/timer_skill.py", "utils/updater.py", "widgets/button.py",
            "plugins/notes_plugin.py",
        }
        for name in code:
            self.write(name, b"source")
        for name in (
            "config/ai_settings.json", "config/settings.json", "config/secrets.py",
            ".env", "local_keys.py", "data/files/personal.py", "data/notes/test.txt",
            "data/ai/memory.json", "data/sounds/reminder.wav", "logs/app.log",
            ".buildozer/android/app/main.py", ".git/config", ".venv/lib/example.py",
            "services/skills/installed.json", "utils/.private.py", "utils/local.json",
            "utils/__pycache__/sample.py", "screens/private/test.kv", "updates/app.zip",
        ):
            self.write(name, b"FAKE_PRIVATE_SENTINEL")

        previous = self.write("backups/M12_OS_backup_existing.zip", b"existing archive")
        backup = self.updater.make_backup()
        with zipfile.ZipFile(backup) as archive:
            self.assertEqual(set(archive.namelist()), code)
            for name in code:
                self.assertEqual(archive.read(name), b"source")
        self.assertEqual(previous.read_bytes(), b"existing archive")
        self.assertEqual(backup.stat().st_mode & 0o077, 0)
        self.assertNotEqual(self.updater.make_backup(), backup)
        self.assertTrue(backup.is_file())

    def test_source_update_preserves_credentials_and_links_and_backs_up_old_code(self):
        code = ("main.py", "config/version.py", "utils/stopwatch.py",
                "services/skills/stopwatch_skill.py")
        for name in code:
            self.write(name, b"old source")
        private = ("config/ai_settings.json", "data/files/private.py",
                   "data/sounds/reminder.wav", "backups/existing.zip")
        for name in private:
            self.write(name, b"FAKE_PRIVATE_SENTINEL")
        external = self.root.parent / "external"
        external.mkdir()
        target = external / "notes.py"
        target.write_bytes(b"FAKE_PRIVATE_SENTINEL")
        (self.root / "screens").symlink_to(external, target_is_directory=True)
        (self.root / "utils/link.py").symlink_to(target)

        update = self.root / "updates/M12_OS0_5_13.zip"
        with zipfile.ZipFile(update, "w") as archive:
            for name in (*code, *private, "screens/notes.py", "utils/link.py"):
                archive.writestr("M12_OS/" + name, b"new source")
            archive.writestr("M12_OS/widgets/new.kv", b"new widget")
            link = zipfile.ZipInfo("M12_OS/utils/archive_link.py")
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(link, "config/ai_settings.json")

        with patch.dict(sys.modules, {"kivy.utils": types.SimpleNamespace(platform="linux")}):
            result = self.updater.install_zip(update)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["files_copied"], len(code) + 1)
        with zipfile.ZipFile(result["backup"]) as archive:
            self.assertEqual(set(archive.namelist()), set(code))
            for name in code:
                self.assertEqual(archive.read(name), b"old source")
                self.assertEqual((self.root / name).read_bytes(), b"new source")
        self.assertEqual((self.root / "widgets/new.kv").read_bytes(), b"new widget")
        self.assertFalse((self.root / "utils/archive_link.py").exists())
        self.assertTrue((self.root / "utils/link.py").is_symlink())
        self.assertTrue((self.root / "screens").is_symlink())
        self.assertEqual(target.read_bytes(), b"FAKE_PRIVATE_SENTINEL")
        for name in private:
            self.assertEqual((self.root / name).read_bytes(), b"FAKE_PRIVATE_SENTINEL")

    def test_linked_backup_directory_refused(self):
        backups = self.root / "backups"
        backups.rmdir()
        backups.symlink_to(self.root / "updates", target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "symbolic link"):
            self.updater.make_backup()
        self.assertEqual(list(backups.iterdir()), [])
