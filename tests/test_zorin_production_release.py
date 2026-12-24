"""Headless regression tests: real .deb container, isolated launcher and release wiring."""
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location("test_m12_" + name, ROOT / "tools" / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


release = load("release")
zorin = load("release_linux")
launcher = load("m12os_zorin_launcher")


class ProductionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, base, name, contents):
        p = base / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(contents)
        return p

    def package(self, ver):
        package = self.root / ("package-" + ver)
        entries = {
            "main.py": ("# production " + ver).encode(),
            "config/version.py": f'VERSION = "{ver}"\n'.encode(),
            "assets/icons/m12os.png": b"icon",
            "data/sounds/reminder.wav": b"default sound",
            "utils/m12_app_icon.py": b"# app icon\n",
        }
        hashes = {}
        for name, raw in entries.items():
            hashes[name] = hashlib.sha256(raw).hexdigest()
            self.write(package / "app", name, raw)
        self.write(package, "manifest.json", json.dumps({"version": ver, "files": hashes}).encode())
        return package

    def test_fresh_production_runtime_is_separate_from_checkout(self):
        package = self.package("0.5.17")
        user = self.root / "user"
        user.mkdir()
        app = launcher.prepare_application(package, user)
        self.assertEqual(app, user / "app")
        self.assertEqual(launcher.read_version(app / "config/version.py"), "0.5.17")
        self.assertTrue((app / "assets/icons/m12os.png").is_file())
        self.assertFalse((app / ".git").exists())
        self.assertFalse((app / ".venv").exists())
        self.assertTrue((user / launcher.MARKER).is_file())

    def test_package_upgrade_preserves_data_settings_and_custom_sound(self):
        user = self.root / "user"
        user.mkdir()
        app = launcher.prepare_application(self.package("0.5.17"), user)
        for name in ("data/notes/personal.txt", "config/settings.json",
                     "data/memory/permanent.json", "data/sounds/reminder.wav"):
            self.write(app, name, b"PERSONAL")
        launcher.prepare_application(self.package("0.5.18"), user)
        self.assertEqual(launcher.read_version(app / "config/version.py"), "0.5.18")
        for name in ("data/notes/personal.txt", "config/settings.json",
                     "data/memory/permanent.json", "data/sounds/reminder.wav"):
            self.assertEqual((app / name).read_bytes(), b"PERSONAL")

    def test_source_app_update_never_downgraded_on_launch(self):
        user = self.root / "user"
        user.mkdir()
        original = self.package("0.5.17")
        app = launcher.prepare_application(original, user)
        self.write(app, "config/version.py", b'VERSION = "0.5.18"\n')
        self.write(app, "main.py", b"# updated by App Update")
        launcher.prepare_application(original, user)
        self.assertEqual((app / "main.py").read_bytes(), b"# updated by App Update")
        self.assertEqual(launcher.read_version(app / "config/version.py"), "0.5.18")

    def test_package_rejects_corrupted_or_private_manifest_entry(self):
        package = self.package("0.5.17")
        user = self.root / "user"
        user.mkdir()
        self.write(package / "app", "main.py", b"changed")
        with self.assertRaisesRegex(ValueError, "Invalid packaged application"):
            launcher.prepare_application(package, user)
        package = self.package("0.5.18")
        name = "data/memory/private.json"
        self.write(package / "app", name, b"secret")
        manifest = json.loads((package / "manifest.json").read_text())
        manifest["files"][name] = hashlib.sha256(b"secret").hexdigest()
        self.write(package, "manifest.json", json.dumps(manifest).encode())
        with self.assertRaisesRegex(ValueError, "Invalid packaged application"):
            launcher.prepare_application(package, user)

    def test_runtime_refuses_symlink_target(self):
        user = self.root / "user"
        (user / "app").mkdir(parents=True)
        external = self.root / "external"
        external.mkdir()
        (user / "app/config").symlink_to(external, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            launcher.prepare_application(self.package("0.5.17"), user)
        self.assertEqual(list(external.iterdir()), [])

    def test_explicit_migration_copies_only_missing_local_data(self):
        dev = self.root / "dev"
        self.write(dev, "main.py", b"# development")
        self.write(dev, "config/version.py", b'VERSION = "0.5.16"\n')
        self.write(dev, "config/settings.json", b"old")
        self.write(dev, "config/ai_settings.example.json", b"example")
        self.write(dev, "data/notes/my-note.txt", b"old note")
        self.write(dev, "data/sounds/reminder.wav", b"old sound")
        self.write(dev, "data/memory/permanent.json", b"memory")
        self.write(dev, ".git/config", b"not user data")
        (dev / "data/notes/link").symlink_to(dev / ".git/config")
        user = self.root / "user"
        user.mkdir()
        app = launcher.prepare_application(self.package("0.5.17"), user)
        self.write(app, "config/settings.json", b"new settings")
        self.assertEqual(launcher.import_personal_data(dev, app), 2)
        self.assertEqual(launcher.import_personal_data(dev, app), 0)
        self.assertEqual((app / "config/settings.json").read_bytes(), b"new settings")
        self.assertEqual((app / "data/notes/my-note.txt").read_bytes(), b"old note")
        self.assertEqual((app / "data/memory/permanent.json").read_bytes(), b"memory")
        self.assertEqual((app / "data/sounds/reminder.wav").read_bytes(), b"default sound")
        self.assertFalse((app / "data/notes/link").exists())
        self.assertFalse((app / "config/ai_settings.example.json").exists())
        self.assertFalse((app / ".git").exists())
        self.assertEqual((dev / "data/memory/permanent.json").read_bytes(), b"memory")

    def test_production_tools_are_source_only_not_android_payload(self):
        for name in ("tools/release_linux.py", "tools/m12os_zorin_launcher.py"):
            self.assertTrue(release.release_file(name))
            self.assertFalse(release.build_file(name))
            self.assertFalse(release.runtime_file(name))

    def test_import_discovery_tolerates_conditional_platform_imports(self):
        stage = self.root / "stage"
        self.write(stage, "main.py", b'import kivy\nfrom PIL import Image\nimport importlib\n'
                                      b'if False:\n from jnius import autoclass\n'
                                      b'importlib.import_module("cv2")\n')
        self.assertTrue({"kivy", "PIL", "jnius", "cv2"} <= zorin.imported_modules(stage, ["main.py"]))

    def test_vendor_roots_are_pinned_from_requirements_and_detected_linux_imports(self):
        stage = self.root / "stage"
        self.write(stage, "requirements.txt", b'kivy==2.3.1\nopenai[realtime]\n')
        self.write(stage, "main.py", b'import sounddevice\nfrom jnius import autoclass\n')
        dist = [SimpleNamespace(metadata={"Name": name}, version=ver) for name, ver in (
            ("Kivy", "2.3.1"), ("openai", "3.0.0"), ("sounddevice", "0.5.5"),
            ("pyjnius", "1.6.1"), ("unrelated-dev", "1.0"),
        )]
        with patch.object(zorin.metadata, "distributions", return_value=dist), patch.object(
            zorin.metadata, "packages_distributions", return_value={"sounddevice": ["sounddevice"],
                                                                     "jnius": ["pyjnius"]},
        ):
            pins, constraints = zorin.dependency_inputs(stage, ["main.py"])
        self.assertEqual(set(pins), {"kivy==2.3.1", "openai[realtime]==3.0.0", "sounddevice==0.5.5"})
        self.assertIn("unrelated-dev==1.0", constraints)
        self.assertNotIn("unrelated-dev==1.0", pins)
        self.assertNotIn("pyjnius==1.6.1", pins)

    def test_vendor_rejects_direct_url_requirements(self):
        stage = self.root / "stage"
        self.write(stage, "requirements.txt", b'openai @ https://example.invalid/private.whl\n')
        with patch.object(zorin.metadata, "distributions", return_value=[]):
            with self.assertRaisesRegex(zorin.ZorinReleaseError, "Direct URL"):
                zorin.dependency_inputs(stage, [])

    @unittest.skipUnless(shutil.which("dpkg-deb"), "Debian package tool unavailable")
    def test_real_deb_container_contains_only_approved_app_files_and_launcher(self):
        stage = self.root / "stage"
        package = self.package("0.5.17")
        shutil.copytree(package / "app", stage)
        manifest = json.loads((package / "manifest.json").read_text())["files"]
        files = dict(manifest)
        source = ROOT / "tools/m12os_zorin_launcher.py"
        files["tools/m12os_zorin_launcher.py"] = zorin.sha(source)
        self.write(stage, "data/notes/private.txt", b"do not ship")
        attempt = self.root / "release"
        attempt.mkdir()
        def fake_vendor(stage, paths, vendor, scratch, env):
            self.write(vendor, "example.py", b"# test stand-in for bundled wheels")
        with patch.object(zorin, "install_vendor", side_effect=fake_vendor):
            deb = zorin.build_zorin_deb(stage, files, manifest, source, "0.5.17",
                                       attempt, None, "3.12")
        self.assertEqual(deb.name, "m12os_0.5.17_amd64.deb")
        self.assertEqual(zorin.run(["dpkg-deb", "--field", deb, "Version"], capture=True), "0.5.17")
        extracted = self.root / "external-extract"
        zorin.run(["dpkg-deb", "--extract", deb, extracted])
        app = extracted / "usr/lib/m12os/app"
        self.assertFalse((app / "data/notes/private.txt").exists())
        self.assertTrue((extracted / "usr/bin/m12os").stat().st_mode & 0o111)
        self.assertTrue((extracted / "usr/share/applications/com.m12os.m12os.production.desktop").is_file())
        self.assertEqual(launcher.read_version(app / "config/version.py"), "0.5.17")
        # Existing Android input snapshot mutation still stops the new build.
        self.write(stage, "main.py", b"changed input")
        with self.assertRaisesRegex(zorin.ZorinReleaseError, "source mismatch"):
            zorin.build_zorin_deb(stage, files, manifest, source, "0.5.17",
                                  attempt, None, "3.12")

    def test_release_requires_all_artifacts_and_verifies_all_digests(self):
        source = (ROOT / "tools/release.py").read_text()
        self.assertIn("len(artifacts) == 5", source)
        self.assertIn("artifacts.append(deb)", source)
        self.assertIn("artifacts.append(apk)", source)
        self.assertIn("remote_builder.build_remote", source)
        self.assertIn("for p in artifacts[:-1]", source)
        self.assertIn("gh(\"release\", \"create\", tag, *map(str, artifacts)", source)
        self.assertIn("build_zorin_deb(stage, files", source)


if __name__ == "__main__":
    unittest.main()
