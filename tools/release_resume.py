"""Reverify a prior coordinated attempt and reuse only same-source artifacts."""
from pathlib import Path
import hashlib
import json
import shutil
import tempfile
import zipfile

from release_snapshot import MANIFEST, REMOTE_TOOLS, safe, require, digest

# Only the newly added coordinator and tests may differ from a legacy attempt.
# None of these files is included in the installers or native source snapshot.
LEGACY_COORDINATOR = "b407926df297eb289f605207f8e810281e54d97b91133e37091f7f900c71b0f3"
RESUME_ONLY = {"tools/release_resume.py", "tests/test_release_resume.py"}


def regular(root, name):
    p = root / name
    require(p.is_file() and not p.is_symlink() and all(
        not parent.is_symlink() for parent in p.parents if parent != root),
        "Missing or linked resume input: " + name)
    return p


def resolve_attempt(path, ver):
    parent = (Path.home() / "Downloads" / ("M12_OS_v" + ver)).resolve()
    original = Path(path).expanduser()
    resolved = original.resolve()
    require(original.is_dir() and not original.is_symlink() and resolved.parent == parent
            and resolved.name.startswith("release-"), "Choose a previous attempt within " + str(parent))
    require((resolved / "test-source").is_dir() and not (resolved / "test-source").is_symlink(),
            "Previous attempt has no reviewed test-source directory")
    return resolved


def verify_previous_source(api, old, files):
    root = old / "test-source"
    require(root.is_dir() and not root.is_symlink(), "Missing previous test-source")
    coordinator = regular(root, "tools/release.py")
    compatible_legacy = digest(coordinator) == LEGACY_COORDINATOR
    previous = {}
    for p in root.rglob("*"):
        n = p.relative_to(root).as_posix()
        if p.is_file() and api.release_file(n):
            previous[n] = digest(regular(root, n))
    required = set(files)
    missing = required - set(previous)
    require(not (set(previous) - required), "Source files were removed since the previous attempt: " +
            ", ".join(sorted(set(previous) - required)))
    require(not missing or (compatible_legacy and missing <= RESUME_ONLY),
            "Source files added since previous attempt: " + ", ".join(sorted(missing)))
    for name in set(previous) & required:
        if name == "tools/release.py" and compatible_legacy:
            continue
        require(previous[name] == files[name], "Source changed since previous attempt: " + name)


def verify_native_snapshot(api, path, files, ver):
    selected = {n: h for n, h in files.items() if api.runtime_file(n) or n in REMOTE_TOOLS
                or n in {"requirements.txt", "utils/macos_aec_bridge.swift"}
                or n in api.DESKTOP_ICON_EXACT}
    require(REMOTE_TOOLS <= selected.keys(), "Missing native source tools")
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        require(len(names) == len(selected) + 1 and set(names) == set(selected) | {MANIFEST},
                "Saved native source ZIP contents differ")
        require(json.loads(z.read(MANIFEST)) == {"version": ver, "files": selected},
                "Saved native source ZIP manifest differs")
        for name, expected in selected.items():
            require(safe(name), "Unsafe snapshot name")
            with z.open(name) as f:
                actual = hashlib.file_digest(f, "sha256").hexdigest()
            require(actual == expected, "Saved native source bytes changed: " + name)


def verified_copy(source, dest):
    require(not dest.exists() and not dest.is_symlink(), "Refusing to replace an artifact: " + dest.name)
    before = digest(source)
    shutil.copy2(source, dest)
    require(digest(dest) == before == digest(source), "Artifact changed during resume: " + dest.name)
    return dest


def verify_deb(api, deb, files, ver, env):
    manifest = {name: h for name, h in files.items() if api.runtime_file(name)}
    for field, expected in (("Package", "m12os"), ("Version", ver), ("Architecture", "amd64")):
        require(api.run(["dpkg-deb", "--field", deb, field], capture=True, env=env) == expected,
                "Saved DEB metadata mismatch: " + field)
    with tempfile.TemporaryDirectory(prefix="verify-resume-deb-", dir=deb.parent) as tmp:
        extracted = Path(tmp)
        api.run(["dpkg-deb", "--extract", deb, extracted], env=env)
        app = extracted / "usr/lib/m12os/app"
        require(app.is_dir() and not app.is_symlink(), "Missing DEB application directory")
        observed = set()
        for path in app.rglob("*"):
            require(not path.is_symlink() and (path.is_dir() or path.is_file()),
                    "Unexpected linked or special DEB source file")
            if path.is_file():
                observed.add(path.relative_to(app).as_posix())
        require(observed == set(manifest), "Saved DEB source contents differ")
        for name, expected in manifest.items():
            require(digest(regular(app, name)) == expected, "Saved DEB source hash mismatch: " + name)
        require(json.loads(regular(extracted, "usr/lib/m12os/manifest.json").read_text()) ==
                {"version": ver, "files": manifest}, "Saved DEB manifest mismatch")
        require(digest(regular(extracted, "usr/bin/m12os")) == files["tools/m12os_zorin_launcher.py"],
                "Saved DEB launcher mismatch")
        require(digest(regular(extracted, "usr/share/icons/hicolor/512x512/apps/m12os.png")) ==
                files["assets/icons/m12os.png"], "Saved DEB icon mismatch")
        desktop = regular(extracted, "usr/share/applications/com.m12os.m12os.production.desktop")
        require(desktop.read_text() == (
            "[Desktop Entry]\nType=Application\nName=M12 OS (Production)\n"
            "Comment=M12 OS personal assistant\nExec=/usr/bin/m12os\n"
            "Icon=m12os\nTerminal=false\nCategories=Utility;\n"
            "StartupWMClass=com.m12os.m12os\nStartupNotify=true\n"
        ), "Saved DEB desktop entry mismatch")
        vendor = extracted / "usr/lib/m12os/vendor"
        require(vendor.is_dir() and not vendor.is_symlink() and any(vendor.iterdir()),
                "Saved DEB bundled dependencies missing")
    print("Reverified saved Zorin DEB:", deb.name, flush=True)


def reuse_local(api, previous, attempt, files, ver, cfg, env, tools, generated):
    snapshot = verified_copy(regular(previous, "native-source.zip"), attempt / "native-source.zip")
    verify_native_snapshot(api, snapshot, files, ver)
    deb_name = f"m12os_{ver}_amd64.deb"
    deb = verified_copy(regular(previous, deb_name), attempt / deb_name)
    verify_deb(api, deb, files, ver, env)
    apk_name = f"m12os-{ver}-arm64-v8a-debug.apk"
    apk = verified_copy(regular(previous, apk_name), attempt / apk_name)
    api.verify_apk(apk, ver, tools, files, env, cfg["app"]["android.minapi"], generated)
    print("Reverified saved Android APK:", apk.name, flush=True)
    return deb, apk, snapshot


def has_result(previous, platform):
    if previous is None:
        return False
    p = previous / (platform + "-result.zip")
    require(not p.is_symlink(), "Refusing linked native result archive")
    return p.is_file() and p.stat().st_size > 0


def reuse_native(api, remote_builder, previous, attempt, snapshot, platform, ver):
    result_name = platform + "-result.zip"
    old_result = regular(previous, result_name)
    result = verified_copy(old_result, attempt / result_name)
    artifact = remote_builder.receive_result(result, platform, ver, digest(snapshot), attempt)
    saved = previous / artifact.name
    if saved.exists():
        require(digest(regular(previous, artifact.name)) == digest(artifact),
                "Saved native artifact differs from verified result receipt")
    print("Reverified saved", platform, "artifact and source receipt:", artifact.name, flush=True)
    return artifact
