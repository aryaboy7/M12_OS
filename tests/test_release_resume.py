"""Offline regression tests for reusing a completed portion of a release."""
import hashlib
import json
from pathlib import Path
import shutil
from contextlib import ExitStack
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import release
import release_resume as resume
import release_snapshot as snapshot
import remote_builder as remote
import release_linux as linux
import release_android as android


class ReleaseResumeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.old = self.root / "release-old"
        self.source = self.old / "test-source"
        self.new = self.root / "release-new"
        self.new.mkdir()
        self.ver = "0.5.18"

    def write(self, name, data, root=None):
        path = (root if root is not None else self.source) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_legacy_coordinator_upgrade_and_source_match(self):
        original = self.write("tools/release.py", b"legacy")
        main = self.write("main.py", b"app")
        files = {"tools/release.py": "x"*64, "main.py": snapshot.digest(main),
                 "tools/release_resume.py": "y"*64, "tests/test_release_resume.py": "z"*64}
        with patch.object(resume, "LEGACY_COORDINATOR", snapshot.digest(original)):
            resume.verify_previous_source(release, self.old, files)
            with self.assertRaisesRegex(ValueError, "Source changed"):
                resume.verify_previous_source(release, self.old, dict(files, **{"main.py": "0"*64}))
            with self.assertRaisesRegex(ValueError, "Source files added"):
                resume.verify_previous_source(release, self.old, dict(files, **{"screens/new.py": "1"*64}))
            with self.assertRaisesRegex(ValueError, "Source files were removed"):
                resume.verify_previous_source(release, self.old, {"tools/release.py": "x"*64})

    def test_repeat_resume_requires_exact_current_source(self):
        coordinator = self.write("tools/release.py", b"current")
        helper = self.write("tools/release_resume.py", b"helper")
        files = {"tools/release.py": snapshot.digest(coordinator),
                 "tools/release_resume.py": snapshot.digest(helper)}
        resume.verify_previous_source(release, self.old, files)
        with self.assertRaisesRegex(ValueError, "Source changed"):
            resume.verify_previous_source(release, self.old, dict(files, **{"tools/release.py": "x"*64}))

    def test_native_source_rechecked(self):
        names = snapshot.REMOTE_TOOLS | {"main.py"}
        files = {n: snapshot.digest(self.write(n, n.encode())) for n in names}
        out = self.old / "native-source.zip"
        snapshot.create_snapshot(self.source, files, self.ver, out, lambda n: n in names)
        resume.verify_native_snapshot(release, out, files, self.ver)
        with self.assertRaisesRegex(ValueError, "manifest differs"):
            resume.verify_native_snapshot(release, out, files, "0.5.19")
        with zipfile.ZipFile(out) as z:
            entries = {n: z.read(n) for n in z.namelist()}
        entries["main.py"] = b"modified"
        with zipfile.ZipFile(out, "w") as z:
            for n, data in entries.items():
                z.writestr(n, data)
        with self.assertRaisesRegex(ValueError, "bytes changed"):
            resume.verify_native_snapshot(release, out, files, self.ver)

    def test_zero_byte_windows_result_is_not_reused(self):
        p = self.write("windows-result.zip", b"", self.old)
        self.assertFalse(resume.has_result(self.old, "windows"))
        self.assertEqual(p.stat().st_size, 0)
        p.write_bytes(b"completed")
        self.assertTrue(resume.has_result(self.old, "windows"))
        self.assertFalse(resume.has_result(None, "windows"))

    def test_reuse_mac_receipt_without_modifying_previous_attempt(self):
        source = self.write("native-source.zip", b"source", self.new)
        name = remote.expected_artifact("macos", self.ver)
        data = b"installer"*200
        saved = self.write(name, data, self.old)
        result = self.old / "macos-result.zip"
        with zipfile.ZipFile(result, "w") as z:
            z.writestr(name, data)
            z.writestr("receipt.json", json.dumps({
                "artifact": name, "version": self.ver, "platform": "macos",
                "sha256": hashlib.sha256(data).hexdigest(),
                "source_sha256": snapshot.digest(source)}))
        initial = snapshot.digest(result)
        output = resume.reuse_native(release, remote, self.old, self.new, source, "macos", self.ver)
        self.assertEqual(output.read_bytes(), data)
        self.assertEqual(saved.read_bytes(), data)
        self.assertEqual(snapshot.digest(result), initial)
        self.assertEqual(snapshot.digest(self.new / result.name), initial)

    def test_attempt_must_be_in_version_directory(self):
        with patch.object(Path, "home", return_value=self.root):
            p = self.root / "Downloads/M12_OS_v0.5.18/release-test"
            (p / "test-source").mkdir(parents=True)
            self.assertEqual(resume.resolve_attempt(p, self.ver), p.resolve())
            with self.assertRaisesRegex(ValueError, "Choose a previous attempt"):
                resume.resolve_attempt(p, "0.5.19")
            with self.assertRaisesRegex(ValueError, "Choose a previous attempt"):
                resume.resolve_attempt(self.old, self.ver)

    @unittest.skipUnless(shutil.which("dpkg-deb"), "Debian package tool unavailable")
    def test_saved_deb_reverification(self):
        stage = self.root / "stage"
        paths = {"main.py", "config/version.py", "assets/icons/m12os.png"}
        files = {n: snapshot.digest(self.write(n, n.encode(), stage)) for n in paths}
        source = self.write("launcher.py", b"#!/usr/bin/python3", self.root)
        files["tools/m12os_zorin_launcher.py"] = snapshot.digest(source)
        def fake_vendor(stage, paths, vendor, scratch, env):
            self.write("example.py", b"# bundled dependency", vendor)
        with patch.object(linux, "install_vendor", side_effect=fake_vendor):
            deb = linux.build_zorin_deb(stage, files, paths, source, self.ver, self.new, None, "3.12")
        resume.verify_deb(release, deb, files, self.ver, None)
        with self.assertRaisesRegex(ValueError, "source hash mismatch"):
            resume.verify_deb(release, deb, dict(files, **{"main.py": "0"*64}), self.ver, None)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Coordinator operates on Linux")
    def test_coordinator_only_calls_missing_native_build(self):
        repo = self.root / "repo"
        (repo / ".git").mkdir(parents=True)
        names = snapshot.REMOTE_TOOLS | {
            "tools/release.py", "tools/release_resume.py", "tools/remote_builder.py",
            "tools/release_linux.py", "tools/release_android.py", "tools/m12os_zorin_launcher.py",
            "utils/macos_aec_bridge.swift", "assets/icons/m12os.icns", "assets/icons/m12os.ico"}
        files = {n: snapshot.digest(self.write(n, n.encode(), repo)) for n in names}
        saved = self.old
        self.write("macos-result.zip", b"completed", saved)
        self.write("windows-result.zip", b"", saved)
        cfg = {"app": {"android.minapi": "24"}}
        with ExitStack() as stack:
            def mock(obj, name, **kw):
                return stack.enter_context(patch.object(obj, name, **kw))
            mock(release, "REPO", new=repo)
            mock(release.os, "chdir")
            mock(release.sys, "argv", new=["release.py", "--version", self.ver, "--resume", str(saved)])
            mock(release.shutil, "which", return_value=True)
            mock(Path, "home", return_value=self.root)
            mock(release, "read_version", return_value=(self.ver, cfg))
            mock(release, "list_releases", return_value=[])
            mock(release, "select_release_version", return_value=self.ver)
            mock(release, "remote_preflight", return_value=("branch", "head"))
            mock(resume, "resolve_attempt", return_value=saved)
            mock(resume, "verify_previous_source")
            mock(release, "clean_build_env", return_value={})
            mock(release, "sdk_tools", return_value=self.root)
            mock(release, "expected_buildozer_files", return_value={})
            cache = mock(release, "find_native_cache")
            mock(linux, "check_zorin_host", return_value="3.12")
            mock(release, "set_version")
            mock(release, "choose_sources", return_value=(files, [], []))
            mock(release, "run")
            mock(release, "verify_snapshot")
            mock(release, "make_stage")
            mock(release, "make_update_zip", return_value=[])
            build_linux = mock(linux, "build_zorin_deb")
            build_android = mock(android, "build_android")
            mock(resume, "reuse_local", return_value=(self.new/"x.deb", self.new/"x.apk", self.new/"native-source.zip"))
            mock(remote, "target_for", side_effect=lambda platform, override: platform)
            preflight = mock(remote, "preflight")
            reuse = mock(resume, "reuse_native", return_value=self.new/"x.dmg")
            build = mock(remote, "build_remote", side_effect=RuntimeError("stop before publication"))
            with self.assertRaisesRegex(RuntimeError, "stop before publication"):
                release.main()
            preflight.assert_called_once_with("windows", "windows")
            build_linux.assert_not_called()
            build_android.assert_not_called()
            cache.assert_not_called()
            self.assertEqual(reuse.call_args.args[-2:], ("macos", self.ver))
            self.assertEqual(build.call_args.args[:2], ("windows", "windows"))

    def test_resume_code_is_release_only(self):
        self.assertTrue(release.release_file("tools/release_resume.py"))
        self.assertFalse(release.build_file("tools/release_resume.py"))
        self.assertFalse(release.runtime_file("tools/release_resume.py"))


if __name__ == "__main__":
    unittest.main()
