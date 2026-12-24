"""Headless tests for the tag snapshot, bundle metadata and user runtime."""
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1] / "tools"


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


release = load("release_macos")
bootstrap = load("macos_bootstrap")


class MacReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, base, name, raw):
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return path

    @unittest.skipUnless(shutil.which("git"), "Git unavailable")
    def test_extract_tag_not_working_tree_or_private_data(self):
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        for name in release.REQUIRED:
            raw = b'VERSION = "0.5.17"\n' if name == "config/version.py" else b"# fixture\n"
            self.write(repo, name, raw)
        self.write(repo, "data/memory/personal.json", b"private")
        self.write(repo, "config/ai_settings.json", b"private")
        self.write(repo, "utils/helper.py", b"source")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
                        "user.email=test@example.invalid", "commit", "-qm", "fixture"], check=True)
        head = release.git(repo, "rev-parse", "HEAD")
        self.write(repo, "utils/helper.py", b"local modified")
        app, build = self.root / "app", self.root / "build"
        files = release.extract_reviewed_source(repo, head, "0.5.17", app, build)
        self.assertEqual((app / "utils/helper.py").read_bytes(), b"source")
        self.assertIn("assets/icons/m12os.png", files)
        self.assertFalse((app / "data/memory/personal.json").exists())
        self.assertFalse((app / "config/ai_settings.json").exists())
        self.assertFalse((app / "utils/macos_aec_bridge.swift").exists())
        self.assertTrue((build / "utils/macos_aec_bridge.swift").is_file())
        self.assertTrue((build / "assets/icons/m12os.icns").is_file())
        with self.assertRaisesRegex(release.ReleaseError, "version"):
            release.extract_reviewed_source(repo, head, "0.5.18", app, build)

    def test_private_paths_not_allowed(self):
        for path in ("data/memory/permanent.json", "config/ai_settings.json",
                     "assets/icons/private.png", "utils/__pycache__/foo.py",
                     "utils/../foo.py", "/main.py"):
            self.assertFalse(release.runtime_file(path))
        for path in ("main.py", "config/version.py", "assets/icons/m12os.png", "services/ai_router.py"):
            self.assertTrue(release.runtime_file(path))

    def test_bundle_metadata(self):
        info = release.bundle_info("0.5.17")
        self.assertEqual(info["CFBundleShortVersionString"], "0.5.17")
        self.assertEqual(info["CFBundleExecutable"], "M12OS")
        self.assertEqual(info["CFBundleIconFile"], "m12os.icns")
        self.assertIn("NSMicrophoneUsageDescription", info)
        self.assertIn("NSCameraUsageDescription", info)

    def package(self, ver):
        pkg = self.root / ("pkg-" + ver)
        entries = {
            "main.py": b"# code",
            "config/version.py": f'VERSION = "{ver}"\n'.encode(),
            "assets/icons/m12os.png": b"icon",
            "utils/macos_aec.py": b"# native bridge",
            "data/sounds/reminder.wav": b"default",
        }
        manifest = {}
        for name, data in entries.items():
            self.write(pkg / "app", name, data)
            manifest[name] = hashlib.sha256(data).hexdigest()
        self.write(pkg, "manifest.json", json.dumps({"version": ver, "files": manifest}).encode())
        bridge = {"macos_aec_bridge.swift": b"swift source", ".m12_mac_aec_bridge": b"signed binary"}
        for name, data in bridge.items():
            self.write(pkg / "native", name, data)
        self.write(pkg / "native", "manifest.json", json.dumps(
            {k: hashlib.sha256(v).hexdigest() for k, v in bridge.items()}).encode())
        return pkg

    def test_production_upgrade_preserves_local_data_and_sounds(self):
        user = self.root / "user"
        user.mkdir()
        pkg = self.package("0.5.17")
        app = bootstrap.prepare_application(pkg, user)
        bootstrap.prepare_native_aec(pkg, app)
        self.write(app, "data/notes/note.txt", b"note")
        self.write(app, "config/settings.json", b"setting")
        self.write(app, "data/sounds/reminder.wav", b"custom")
        pkg2 = self.package("0.5.18")
        bootstrap.prepare_application(pkg2, user)
        bootstrap.prepare_native_aec(pkg2, app)
        self.assertEqual(bootstrap.read_version(app / "config/version.py"), "0.5.18")
        self.assertEqual((app / "data/notes/note.txt").read_bytes(), b"note")
        self.assertEqual((app / "config/settings.json").read_bytes(), b"setting")
        self.assertEqual((app / "data/sounds/reminder.wav").read_bytes(), b"custom")
        self.assertTrue((app / "utils/.m12_mac_aec_bridge").stat().st_mode & 0o111)

    def test_newer_source_update_is_not_downgraded(self):
        user = self.root / "user"
        user.mkdir()
        pkg = self.package("0.5.17")
        app = bootstrap.prepare_application(pkg, user)
        self.write(app, "config/version.py", b'VERSION = "0.5.18"\n')
        bootstrap.prepare_application(pkg, user)
        self.assertEqual(bootstrap.read_version(app / "config/version.py"), "0.5.18")

    def test_native_helper_tampering_rejected(self):
        user = self.root / "user"
        user.mkdir()
        pkg = self.package("0.5.17")
        app = bootstrap.prepare_application(pkg, user)
        self.write(pkg / "native", ".m12_mac_aec_bridge", b"tampered")
        with self.assertRaisesRegex(ValueError, "Invalid bundled macOS AEC"):
            bootstrap.prepare_native_aec(pkg, app)

    def test_native_helper_does_not_require_runtime_compile(self):
        user = self.root / "user"
        user.mkdir()
        pkg = self.package("0.5.17")
        app = bootstrap.prepare_application(pkg, user)
        bootstrap.prepare_native_aec(pkg, app)
        source, binary = app / "utils/macos_aec_bridge.swift", app / "utils/.m12_mac_aec_bridge"
        self.assertGreaterEqual(binary.stat().st_mtime_ns, source.stat().st_mtime_ns)
        self.assertEqual(binary.read_bytes(), b"signed binary")

    def test_direct_url_requirements_rejected(self):
        req = self.write(self.root, "requirements.txt", b"requests @ https://example.invalid/wheel.whl\n")
        with self.assertRaisesRegex(release.ReleaseError, "Only ordinary"):
            release.requirement_lines(req)

    def test_requirement_markers_and_extras_preserved(self):
        req = self.write(self.root, "requirements.txt",
                         b'kivy==2.3.1\nopenai[realtime]\npygame-ce==2.5.7; python_version >= "3.14"\n')
        self.assertEqual(len(release.requirement_lines(req)), 3)

    def test_local_import_preserves_source_and_existing_target(self):
        user = self.root / "user"
        user.mkdir()
        app = bootstrap.prepare_application(self.package("0.5.17"), user)
        dev = self.root / "dev"
        self.write(dev, "main.py", b"old")
        self.write(dev, "config/version.py", b'VERSION = "0.5.3"\n')
        self.write(dev, "data/notes/note.txt", b"note")
        self.write(dev, "config/settings.json", b"old")
        self.write(app, "config/settings.json", b"new")
        self.assertEqual(bootstrap.import_personal_data(dev, app), 1)
        self.assertEqual((app / "config/settings.json").read_bytes(), b"new")
        self.assertEqual((dev / "data/notes/note.txt").read_bytes(), b"note")


if __name__ == "__main__":
    unittest.main()
