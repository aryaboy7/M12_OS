"""The Mac fixes are actual release files, not runtime-only modifications."""
from pathlib import Path
import hashlib
import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import release
import release_macos
import macos_bootstrap


FIXED = {
    "main.py",
    "screens/ai_screen.py",
    "services/realtime_voice_service.py",
    "services/skills/image_skill.py",
    "services/conversation_photos.py",
    "utils/macos_camera_orientation.py",
    "utils/macos_image_search.py",
}


class MacFixesReleaseTests(unittest.TestCase):
    def test_release_source_and_update_include_all_fixes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {n: release.digest(ROOT / n) for n in FIXED}
            for name in files:
                self.assertTrue(release.runtime_file(name), name)
                self.assertTrue(release_macos.runtime_file(name), name)
                self.assertTrue(macos_bootstrap.allowed_app_file(name), name)
            out = root / "app-update.zip"
            release.make_update_zip(files, ROOT, out)
            with zipfile.ZipFile(out) as z:
                self.assertEqual(set(z.namelist()), {"M12_OS/" + n for n in FIXED})
                for name in FIXED:
                    self.assertEqual(hashlib.sha256(z.read("M12_OS/" + name)).hexdigest(), files[name])

    def test_install_and_relaunch_keep_fixed_source_and_existing_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "bundle"
            user = root / "user"
            user.mkdir()
            app = user / "app"
            data = app / "data"
            data.mkdir(parents=True)
            private = data / "personal-test.json"
            private.write_text("keep my existing data")
            (app / "config").mkdir()
            (app / "config/version.py").write_text('VERSION = "0.0.1"\n')
            (app / "main.py").write_text("# previous app\n")
            files = {}
            for name in FIXED | {"config/version.py"}:
                dest = package / "app" / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / name, dest)
                files[name] = release.digest(dest)
            ver = release_macos.read_version((ROOT / "config/version.py").read_bytes())
            (package / "manifest.json").write_text(json.dumps({"version": ver, "files": files}))
            for _ in range(2):
                result = macos_bootstrap.prepare_application(package, user)
                self.assertEqual(result, app)
                self.assertEqual(private.read_text(), "keep my existing data")
                for name, digest in files.items():
                    self.assertEqual(release.digest(app / name), digest, name)
