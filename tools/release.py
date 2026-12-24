#!/usr/bin/env python3
"""M12 OS: one coordinated Linux, Android, macOS and Windows production release."""
from __future__ import annotations

import argparse
import ast
import configparser
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

REPO = Path(__file__).resolve().parents[1]
GITHUB = "aryaboy7/M12_OS"
PACKAGE = "com.m12os.m12os"
# Toolchain revision from the user's successful Android v0.5.5 build.
# This is a dependency pin, not a hardcoded app release version.
TESTED_P4A_REVISION = "7af1d132"
# Existing Android installation identity, NOT a secret or a release version.
SIGNER_SHA256 = "7bfa22f219b98f56311a2b87d2c473e66fb3917f9ab2ada104e65ca6408c7a4b"
RUNTIME_DIRS = {"screens", "services", "utils", "widgets", "plugins"}
CODE_EXTS = {".py", ".kv"}
ASSET_EXTS = {".png", ".jpg", ".jpeg", ".atlas", ".wav", ".mp3", ".m4a"}
# Approved M12 OS artwork: never allow an entire assets directory.
ANDROID_ICON_EXACT = {
    "assets/icons/m12os.png",
    "assets/icons/m12os_android_foreground.png",
    "assets/icons/m12os_android_background.png",
}
# These desktop packaging resources belong in Git, not in the Android APK.
DESKTOP_ICON_EXACT = {
    "assets/icons/m12os.ico",
    "assets/icons/m12os.icns",
}
RUNTIME_EXACT = {"main.py", "config/version.py", "data/sounds/reminder.wav",
                 "data/sounds/reminder2.wav"} | ANDROID_ICON_EXACT
BUILD_EXACT = {"buildozer.spec", "requirements.txt", "tools/p4a_hooks.py"}
RELEASE_EXACT = {"tools/release.py", "tools/README_release.txt",
                 "tools/zorin_release.py", "tools/m12os_zorin_launcher.py",
                 "tools/release_linux.py", "tools/release_android.py",
                 "tools/release_macos.py", "tools/release_windows.py",
                 "tools/macos_bootstrap.py", "tools/windows_bootstrap.py",
                 "tools/M12OSLauncher.c", "tools/release_snapshot.py",
                 "tools/remote_builder.py", "tools/release_resume.py", "tools/README_multiplatform_release.txt",
                 "utils/macos_aec_bridge.swift"} | DESKTOP_ICON_EXACT
BLOCKED_PARTS = {"__pycache__", "backups", "updates", "logs", "current_phone_snapshot",
                 "phone_data_before_restore", "restore_payload", "recovered_m12_data"}
REL_VERSION = re.compile(r"\d+\.\d+\.\d+")
SECRET_PATTERNS = (
    re.compile(rb"\bsk-(?:proj-|ant-api\d+-)?[A-Za-z0-9_-]{35,}\b"),
    re.compile(rb"\b(?:ghp_|github_pat_)[A-Za-z0-9_]{25,}\b"),
    re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)


class ReleaseError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise ReleaseError(message)


def run(args, *, cwd=REPO, capture=False, env=None):
    args = [str(a) for a in args]
    result = subprocess.run(args, cwd=cwd, env=env, check=True,
                            stdout=subprocess.PIPE if capture else None,
                            text=True)
    return result.stdout.strip() if capture else None


def git(*args):
    return run(["git", *args], capture=True)


def git_paths(*args):
    data = subprocess.check_output(["git", *args, "-z"], cwd=REPO)
    return {os.fsdecode(x) for x in data.split(b"\0") if x}


def gh(*args, capture=False):
    return run(["gh", *args, "--repo", GITHUB], capture=capture)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_parts(name):
    path = PurePosixPath(name)
    return (not path.is_absolute() and bool(path.parts) and "\\" not in name
            and all(p not in {".", ".."} and not p.startswith(".")
                    and p not in BLOCKED_PARTS for p in path.parts))


def runtime_file(name):
    if not safe_parts(name):
        return False
    path = PurePosixPath(name)
    return name in RUNTIME_EXACT or (
        path.parts[0] in RUNTIME_DIRS and path.suffix.lower() in CODE_EXTS | ASSET_EXTS
    )


def build_file(name):
    if not safe_parts(name):
        return False
    path = PurePosixPath(name)
    return (runtime_file(name) or name in BUILD_EXACT
            or (path.parts[0] == "android_src" and path.suffix in {".java", ".xml", ".kt"})
            or (path.parts[0] == "android_libs" and path.suffix in {".aar", ".jar"})
            or (path.parts[0] == "recipes" and path.suffix in {
                ".py", ".patch", ".txt", ".c", ".h", ".cpp", ".sh", ".json", ".xml"}))


def release_file(name):
    path = PurePosixPath(name)
    return (build_file(name) or name in RELEASE_EXACT
            or (safe_parts(name) and path.parts[0] == "tests" and path.suffix == ".py"))


def version_tuple(s):
    require(REL_VERSION.fullmatch(s) is not None, f"Invalid release version: {s}")
    return tuple(map(int, s.split(".")))


def read_version(root):
    tree = ast.parse((root / "config/version.py").read_text())
    value = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "VERSION" for t in node.targets):
            value = ast.literal_eval(node.value)
    require(isinstance(value, str), "No literal VERSION in config/version.py")
    version_tuple(value)
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(root / "buildozer.spec")
    require(cfg["app"]["version"] == value, "Version differs in buildozer.spec")
    require(cfg["app"]["package.domain"] + "." + cfg["app"]["package.name"] == PACKAGE,
            "Android package identity changed")
    return value, cfg


def set_version(root, old, new):
    """Update the two version declarations only; roll back on write failure."""
    if old == new:
        return
    require(version_tuple(new) > version_tuple(old), "Cannot decrease source version")
    paths = [root / "config/version.py", root / "buildozer.spec"]
    originals = [p.read_bytes() for p in paths]
    replacements = []
    rules = (rb'(?m)^(VERSION[ \t]*=[ \t]*")[^"]+(")[ \t]*$', rb'(?m)^(version\s*=\s*)[^\r\n]+$')
    for raw, rule in zip(originals, rules):
        def replace(match):
            return match.group(1) + new.encode("ascii") + (
                match.group(2) if match.lastindex == 2 else b"")
        updated, count = re.subn(rule, replace, raw)
        require(count == 1, "Unexpected version declaration; refusing version change")
        replacements.append(updated)
    written = []
    try:
        for p, old_bytes, updated in zip(paths, originals, replacements):
            require(p.read_bytes() == old_bytes, f"File changed during version bump: {p.name}")
            p.write_bytes(updated)
            written.append(p)
        require(read_version(root)[0] == new, "Version update verification failed")
    except Exception:
        for p in written:
            p.write_bytes(originals[paths.index(p)])
        raise
    print(f"Source version updated: {old} → {new}")


def expected_version_code(ver, minapi):
    major, minor, patch = version_tuple(ver)
    require(0 <= minor < 100 and 0 <= patch < 100,
            "Version components must fit Python-for-Android numbering")
    value = int(f"10{int(minapi)}{major * 10000 + minor * 100 + patch}")
    require(0 < value <= 2100000000, "Android versionCode out of range")
    return value


def choose_sources():
    tracked = git_paths("ls-files", "--cached")
    untracked = git_paths("ls-files", "--others", "--exclude-standard")
    private_tracked = sorted(n for n in tracked if (
        PurePosixPath(n).parts[0] in {"data", "config", "logs", "backups", "updates", ".idea"}
        and n not in RUNTIME_EXACT and n != "config/ai_settings.example.json"))
    require(not private_tracked,
            "Private or unreviewed paths still tracked by Git: " + ", ".join(private_tracked))
    # New code and the exact approved icons are eligible; unrelated images,
    # documents and runtime data are not.
    eligible = {p for p in tracked if release_file(p)}
    eligible |= {p for p in untracked if release_file(p)
                 and (PurePosixPath(p).suffix in {".py", ".kv", ".java", ".xml", ".kt", ".patch"}
                      or p in RELEASE_EXACT or p in ANDROID_ICON_EXACT)}
    require(ANDROID_ICON_EXACT <= eligible,
            "Missing or Git-ignored approved Android icons: " +
            ", ".join(sorted(ANDROID_ICON_EXACT - eligible)))
    require(RUNTIME_EXACT <= eligible and BUILD_EXACT <= eligible,
            "Required tracked source or built-in files missing")
    files = {}
    for name in sorted(eligible):
        path = REPO / name
        require(path.is_file() and not path.is_symlink()
                and not any(parent.is_symlink() for parent in path.parents if parent != REPO),
                f"Missing file or symlink in release inputs: {name}")
        if path.suffix in {".py", ".kv", ".java", ".xml", ".kt", ".txt", ".json", ".spec", ".sh", ".c", ".swift"}:
            payload = path.read_bytes()
            # The release script itself contains the detector pattern strings.
            if name != "tools/release.py":
                require(not any(pattern.search(payload) for pattern in SECRET_PATTERNS),
                        f"Possible embedded secret in {name}; inspect before publishing")
        files[name] = digest(path)
    modified = git_paths("diff", "--name-only")
    require(not ((modified | untracked) & {n for n in RUNTIME_EXACT if n.startswith("data/")}),
            "Built-in sounds have local changes; inspect them separately before release")
    changes = sorted((modified | untracked) & eligible)
    excluded_changes = sorted((modified | untracked) - set(changes))
    return files, changes, excluded_changes


def verify_snapshot(files):
    for name, expected in files.items():
        path = REPO / name
        require(path.is_file() and not path.is_symlink() and digest(path) == expected,
                f"Source changed during release: {name}")


def make_stage(files, stage):
    for name in files:
        if build_file(name):
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / name, target)
    # Apply the SDK workaround ONLY in the build copy, not the repository.
    spec = stage / "buildozer.spec"
    s = spec.read_text()
    s = re.sub(r"(?m)^\s*android\.skip_update\s*=.*\n?", "", s)
    require("[app]" in s, "Missing [app] in buildozer.spec")
    spec.write_text(s.replace("[app]", "[app]\nandroid.skip_update = True", 1))


def find_native_cache(repo):
    """Use the native platform distribution that already built on this host.

    A fresh develop checkout pulled in a newer Python/Kivy recipe whose SDL2
    discovery selected host x86-64 headers during the ARM64 compile.
    Never reset, delete, or update a developer's known-good cache.
    """
    platform_dir = repo / ".buildozer/android/platform"
    p4a = platform_dir / "python-for-android"
    dist_file = platform_dir / "build-arm64-v8a/dists/m12os/dist_info.json"
    require(p4a.is_dir() and dist_file.is_file(),
            "Existing tested native build cache not found. Preserve the repository's .buildozer directory.")
    revision = run(["git", "-C", p4a, "rev-parse", "HEAD"], capture=True)
    require(revision.startswith(TESTED_P4A_REVISION),
            "Existing python-for-android revision differs from the tested toolchain "
            + TESTED_P4A_REVISION + "; refusing an unverified native rebuild")
    info = json.loads(dist_file.read_text())
    require(set(info.get("archs", [])) == {"arm64-v8a"}
            and str(info.get("ndk_api")) == "24"
            and info.get("bootstrap") == "sdl2"
            and {"python3", "kivy", "pyjnius", "openai", "httpx2", "jiter", "websockets"}
            <= set(info.get("recipes", [])),
            "Previously built native distribution is incompatible")
    print(f"Using existing native dependency cache (python-for-android {revision[:8]})")
    return platform_dir.resolve()


def attach_native_cache(stage, platform_dir):
    # Share the native dependencies only. .buildozer/android/app, state,
    # the source tree and bin remain isolated to the new release attempt.
    require(platform_dir.is_dir(), "Native platform cache unavailable")
    dest = stage / ".buildozer/android/platform"
    dest.parent.mkdir(parents=True, exist_ok=True)
    require(not dest.exists() and not dest.is_symlink(), "Build platform already exists")
    dest.symlink_to(platform_dir, target_is_directory=True)
    spec = stage / "buildozer.spec"
    raw = spec.read_text()
    raw = re.sub(r"(?m)^[ \t]*p4a\.source_dir[ \t]*=.*(?:\n|$)", "", raw)
    # Explicit checkout prevents Buildozer from updating/resetting p4a.
    spec.write_text(raw.replace("[app]", "[app]\np4a.source_dir = "
                                           + str(platform_dir / "python-for-android"), 1))


def make_update_zip(files, stage, output):
    # The built-in sounds belong in the APK, not the in-app update; this
    # avoids overwriting even a customized reminder sound on an existing phone.
    names = sorted(p for p in files if runtime_file(p) and not p.startswith("data/"))
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as z:
        for name in names:
            path = stage / name
            require(digest(path) == files[name], f"Build input changed: {name}")
            z.write(path, "M12_OS/" + name)
    with zipfile.ZipFile(output) as z:
        require(z.testzip() is None, "Corrupt App Update ZIP")
        require(set(z.namelist()) == {"M12_OS/" + p for p in names},
                "Unexpected update ZIP entries")
        for name in names:
            require(hashlib.sha256(z.read("M12_OS/" + name)).hexdigest() == files[name],
                    f"ZIP source mismatch: {name}")
    return names


def clean_build_env():
    # Avoid Buildozer dumping tokens/passwords from the developer shell on error.
    keep = {"HOME", "PATH", "LANG", "LANGUAGE", "USER", "LOGNAME", "TERM",
            "VIRTUAL_ENV", "TMPDIR", "TZ"}
    env = {k: v for k, v in os.environ.items() if k in keep or k.startswith("LC_")}
    jdk = Path("/usr/lib/jvm/java-17-openjdk-amd64")
    if not (jdk / "bin/javac").is_file():
        jdk = Path(os.environ.get("JAVA_HOME", ""))
    require((jdk / "bin/javac").is_file(), "Java 17 JDK is missing")
    env["JAVA_HOME"] = str(jdk)
    env["PATH"] = os.pathsep.join([str(jdk / "bin"), str(Path(sys.executable).parent),
                                  env.get("PATH", "")])
    javac = run([jdk / "bin/javac", "-version"], capture=True, env=env)
    require(re.search(r"\bjavac 17(?:\.|$)", javac), "Java 17 required")
    return env


def sdk_tools(cfg):
    sdk = Path.home() / ".buildozer/android/platform/android-sdk"
    require((sdk / "platforms" / ("android-" + cfg["app"]["android.api"]) / "android.jar").is_file(),
            "Required Android SDK platform is not installed")
    paths = [p for p in (sdk / "build-tools").glob("*") if p.is_dir()
             and REL_VERSION.fullmatch(p.name) and
             all((p / tool).is_file() for tool in ("aapt", "apksigner", "aidl"))]
    require(paths, "No complete stable Android SDK Build Tools installed")
    return max(paths, key=lambda p: version_tuple(p.name))


def expected_buildozer_files():
    """Generated startup file: match the installed Buildozer dependency exactly."""
    spec = importlib.util.find_spec("buildozer")
    require(spec is not None and spec.origin, "Cannot locate installed Buildozer package")
    expected = Path(spec.origin).resolve().parent / "sitecustomize.py"
    require(expected.is_file(), "Installed Buildozer startup template not found")
    return {"sitecustomize.py": digest(expected)}


def verify_apk_source(apk, files, generated=None):
    # Buildozer copies its own sitecustomize.py into the app. Unlike arbitrary
    # extra files, accept that exact known dependency template only.
    if generated is None:
        generated = expected_buildozer_files()

    with zipfile.ZipFile(apk) as z:
        require(z.testzip() is None, "APK ZIP corrupt")
        require("assets/private.tar" in z.namelist(), "Missing Python source payload")
        with z.open("assets/private.tar") as raw, tarfile.open(fileobj=raw, mode="r|*") as tar:
            seen = set()
            unexpected = []
            for member in tar:
                name = member.name.removeprefix("./").rstrip("/")
                if name in {"", "."}:
                    continue
                require(safe_parts(name), f"Unsafe APK payload path: {name}")
                require(member.isdir() or member.isfile(), f"Unexpected archive entry: {name}")
                if member.isdir():
                    parts = PurePosixPath(name).parts
                    if parts[0] in {"config", "data"}:
                        require(name in {"config", "data", "data/sounds"},
                                f"Private directory in APK: {name}")
                    continue
                if name == "p4a_env_vars.txt":
                    require(name not in seen, "Duplicate p4a environment file")
                    seen.add(name)
                    require(member.size < 4096, "Unexpected p4a environment file size")
                    payload = tar.extractfile(member).read().decode("ascii")
                    require(all(re.fullmatch(
                        r"(?:P4A_IS_WINDOWED|KIVY_ORIENTATION|P4A_NUMERIC_VERSION|P4A_MINSDK)=[A-Za-z0-9_. -]*",
                        line) for line in payload.splitlines()),
                        "Unexpected p4a runtime environment field")
                    continue
                if name in generated:
                    require(name == "sitecustomize.py" and name not in seen,
                            f"Unexpected generated APK payload path: {name}")
                    seen.add(name)
                    f = tar.extractfile(member)
                    h = hashlib.sha256()
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(chunk)
                    require(h.hexdigest() == generated[name],
                            f"Generated startup file differs from installed Buildozer: {name}")
                    continue
                # Every packaged project file must come from the isolated stage.
                # Buildozer's spec can differ only by its temporary skip-update flag.
                if name not in files or not build_file(name):
                    unexpected.append(name)
                    continue
                require(name not in seen, f"Duplicate APK payload file: {name}")
                seen.add(name)
                if name != "buildozer.spec":
                    f = tar.extractfile(member)
                    h = hashlib.sha256()
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(chunk)
                    require(h.hexdigest() == files[name], f"APK source mismatch: {name}")
            require(not unexpected, "Unexpected APK payload files: " + ", ".join(sorted(unexpected)))
            expected = {n for n in files if runtime_file(n)}
            require(expected <= seen, "APK missing runtime source/assets: "
                    + ", ".join(sorted(expected - seen)))


RESTART_CLASS = "com.m12os.m12os.M12RestartActivity"
RESTART_JAVA = "android_src/com/m12os/m12os/M12RestartActivity.java"


def verify_restart_component(apk, manifest):
    """Reject a release missing the native restart helper or exposing it."""
    lines = manifest.splitlines()
    blocks = []
    for i, line in enumerate(lines):
        if re.match(r"^\s*E: activity(?:\s|$)", line):
            indent = len(line) - len(line.lstrip())
            end = i + 1
            while end < len(lines):
                item = lines[end]
                if re.match(r"^\s*E:", item) and len(item) - len(item.lstrip()) <= indent:
                    break
                end += 1
            blocks.append("\n".join(lines[i:end]))
    activity = next((b for b in blocks if re.search(
        r'android:name(?:\([^)]*\))?="com\.m12os\.m12os\.M12RestartActivity"', b)), None)
    require(activity, "APK missing M12RestartActivity in AndroidManifest.xml")
    require(re.search(r'android:exported(?:\([^)]*\))?=(?:\(type 0x12\))?(?:0x0|false)(?:\s|$)',
                      activity), "M12RestartActivity must not be exported")
    require(re.search(r'android:process(?:\([^)]*\))?="(?:com\.m12os\.m12os)?:m12_restart"',
                      activity), "M12RestartActivity must use its separate process")
    require(re.search(r'android:taskAffinity(?:\([^)]*\))?="com\.m12os\.m12os\.restart"',
                      activity), "M12RestartActivity must use a separate task")
    descriptor = b"Lcom/m12os/m12os/M12RestartActivity;"
    with zipfile.ZipFile(apk) as z:
        require(any(descriptor in z.read(name) for name in z.namelist()
                    if re.fullmatch(r"classes(?:\d+)?\.dex", name)),
                "M12RestartActivity was not compiled into Android DEX")
    print("M12 native restart component verified")


UPDATE_INSTALLER_JAVA = "android_src/com/m12os/m12os/M12UpdateInstaller.java"


def verify_update_installer(apk, manifest, paths):
    require(re.search(r'android:name(?:\([^)]*\))?="android\.permission\.REQUEST_INSTALL_PACKAGES"',
                      manifest), "APK missing user-authorized install permission")
    lines = manifest.splitlines()
    block = None
    for i, line in enumerate(lines):
        if not re.match(r"^\s*E: provider(?:\s|$)", line):
            continue
        indent = len(line) - len(line.lstrip())
        end = i + 1
        while end < len(lines):
            if re.match(r"^\s*E:", lines[end]) and len(lines[end]) - len(lines[end].lstrip()) <= indent:
                break
            end += 1
        candidate = "\n".join(lines[i:end])
        if re.search(r'android:name(?:\([^)]*\))?="com\.m12os\.m12os\.M12UpdateFileProvider"',
                     candidate):
            block = candidate
            break
    require(block, "APK missing the private update FileProvider")
    require(re.search(r'android:exported(?:\([^)]*\))?=(?:\(type 0x12\))?(?:0x0|false)(?:\s|$)',
                      block), "Update FileProvider must not be exported")
    require(re.search(r'android:authorities(?:\([^)]*\))?="com\.m12os\.m12os\.m12updates"', block),
            "Update FileProvider authority mismatch")
    require(re.search(r'android:grantUriPermissions(?:\([^)]*\))?=(?:\(type 0x12\))?(?:0xffffffff|true)(?:\s|$)',
                      block), "Update FileProvider does not grant temporary file access")
    # No root-path/files-path/external-path or extra cache paths.
    require(re.findall(r"^\s*E:\s*([\w-]+)", paths, re.M) == ["paths", "cache-path"]
            and re.search(r'\bpath(?:\([^)]*\))?="m12_updates/"', paths),
            "Update FileProvider must expose only m12_updates/ in app cache")
    with zipfile.ZipFile(apk) as z:
        dex = [z.read(n) for n in z.namelist() if re.fullmatch(r"classes(?:\d+)?\.dex", n)]
        for name in ("M12UpdateInstaller", "M12UpdateFileProvider"):
            desc = ("Lcom/m12os/m12os/" + name + ";").encode()
            require(any(desc in raw for raw in dex), f"{name} was not compiled into DEX")
    print("Private Android APK updater component verified")


def verify_apk(apk, ver, tools, files, env, minapi=24, generated=None):
    badging = run([tools / "aapt", "dump", "badging", apk], capture=True, env=env)
    package = re.search(r"^package: name='([^']+)' versionCode='(\d+)' versionName='([^']+)'",
                        badging, re.M)
    require(package and package.group(1) == PACKAGE and package.group(3) == ver,
            "APK package/version mismatch")
    code = int(package.group(2))
    require(code == expected_version_code(ver, minapi) and "arm64-v8a" in badging,
            "APK versionCode or CPU architecture invalid")
    certs = run([tools / "apksigner", "verify", "--print-certs", apk], capture=True, env=env)
    hashes = set(re.findall(r"certificate SHA-256 digest:\s*([a-fA-F0-9]{64})", certs))
    require(hashes and {h.lower() for h in hashes} == {SIGNER_SHA256},
            "APK signing certificate differs from installed M12 OS")
    verify_apk_source(apk, files, generated)
    if RESTART_JAVA in files:
        manifest = run([tools / "aapt", "dump", "xmltree", apk, "AndroidManifest.xml"],
                       capture=True, env=env)
        verify_restart_component(apk, manifest)
    if UPDATE_INSTALLER_JAVA in files:
        manifest = run([tools / "aapt", "dump", "xmltree", apk, "AndroidManifest.xml"],
                       capture=True, env=env)
        paths = run([tools / "aapt", "dump", "xmltree", apk, "res/xml/m12_update_paths.xml"],
                    capture=True, env=env)
        verify_update_installer(apk, manifest, paths)
    print(f"APK verified: {PACKAGE}, {ver}, versionCode={code}, signer={SIGNER_SHA256}")


def list_releases():
    return json.loads(gh("release", "list", "--limit", "100", "--json",
                         "tagName,isDraft,isPrerelease,isLatest", capture=True))


def published_versions(releases):
    versions = []
    for item in releases:
        if not item["isDraft"] and not item["isPrerelease"]:
            match = re.search(r"\d+\.\d+\.\d+", item["tagName"])
            if match:
                versions.append(version_tuple(match.group()))
    return versions


def select_release_version(current, releases, requested=None):
    """Increment once after publication; retain a previously prepared candidate."""
    local = version_tuple(current)
    versions = published_versions(releases)
    latest = max(versions) if versions else None
    require(latest is None or local >= latest,
            "Local source is older than an already published release; update the source first")
    if requested is not None:
        selected = version_tuple(requested)
        require(selected >= local, "Cannot decrease source version")
        require(latest is None or selected > latest, "Requested version is already published")
        return requested
    if latest is None or local > latest:
        return current  # A new/unpublished candidate: do not increment on retry.
    major, minor, patch = local
    patch += 1
    if patch == 100:
        minor += 1
        patch = 0
    if minor == 100:
        major += 1
        minor = 0
    return f"{major}.{minor}.{patch}"


def remote_preflight(tag, ver, releases=None):
    origin = git("remote", "get-url", "origin")
    require(origin.rstrip("/") in {f"https://github.com/{GITHUB}.git",
                                  f"https://github.com/{GITHUB}",
                                  f"git@github.com:{GITHUB}.git",
                                  f"ssh://git@github.com/{GITHUB}.git"},
            "Unexpected GitHub origin")
    branch = git("branch", "--show-current")
    require(branch, "Detached HEAD is not a release branch")
    head = git("rev-parse", "HEAD")
    remote = git("ls-remote", "origin", "refs/heads/" + branch).split()
    require(remote and remote[0] == head,
            "Local branch and GitHub must match before publishing; no automatic merge/push")
    require(not git("diff", "--cached", "--name-only"), "Unrelated staged changes; unstage first")
    require(not git("ls-remote", "origin", "refs/tags/" + tag), "Release tag already exists")
    run(["gh", "auth", "status"])
    if releases is None:
        releases = list_releases()
    require(not any(r["tagName"] == tag for r in releases),
            "Release/draft already exists; refusing overwrite")
    for r in releases:
        if not r["isDraft"] and not r["isPrerelease"]:
            remote_ver = re.search(r"\d+\.\d+\.\d+", r["tagName"])
            if remote_ver:
                require(version_tuple(ver) > version_tuple(remote_ver.group()),
                        f"Version must exceed published release {r['tagName']}")
    return branch, head


PLATFORMS = ("linux", "android", "macos", "windows")


def selected_platforms(value, build_only):
    values = value.split(",") if value else list(PLATFORMS)
    require(len(values) == len(set(values)) and set(values) <= set(PLATFORMS) and values,
            "Choose linux,android,macos,windows with no duplicates")
    require(build_only or set(values) == set(PLATFORMS),
            "Publishing requires all four platforms; subset builds are build-only")
    return tuple(p for p in PLATFORMS if p in values)


def main():
    os.chdir(REPO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", help="Optional explicit X.Y.Z release version")
    parser.add_argument("--notes", help="Optional user-facing release notes")
    parser.add_argument("--build-only", action="store_true",
                        help="Build current source version without GitHub changes")
    parser.add_argument("--platforms", help="Comma-separated subset for build-only")
    parser.add_argument("--mac-host", help="SSH alias for Apple Silicon Mac (default m12-mac)")
    parser.add_argument("--windows-host", help="SSH alias for x64 Windows (default m12-windows)")
    parser.add_argument("--resume", type=Path, help="Resume an earlier verified local build; reuse DEB/APK and completed native artifacts")
    args = parser.parse_args()
    platforms = selected_platforms(args.platforms, args.build_only)
    require(sys.platform.startswith("linux"), "Run the master coordinator on the Zorin build host")
    require((REPO / ".git").exists(), "Run from the M12 OS repository")
    from release_linux import ZorinReleaseError, build_zorin_deb, check_zorin_host
    import release_android
    import remote_builder
    from release_snapshot import create_snapshot, REMOTE_TOOLS
    import release_resume
    for tool in ("git",) + (() if args.build_only else ("gh",)) + (("buildozer",) if "android" in platforms else ()):
        require(shutil.which(tool), f"Required tool not found: {tool}")
    current, cfg = read_version(REPO)
    if args.build_only:
        require(args.version is None or args.version == current,
                "Build-only uses the current source version; it never increments it")
        ver = current
        branch = start_head = None
    else:
        releases = list_releases()
        ver = select_release_version(current, releases, args.version)
        branch, start_head = remote_preflight("M12_OS" + ver, ver, releases=releases)
    previous = None
    if args.resume is not None:
        require(not args.build_only and current == ver,
                "Resume uses the current prepared unpublished release version")
        previous = release_resume.resolve_attempt(args.resume, ver)
        print("Resuming verified release attempt:", previous, flush=True)
    tag = "M12_OS" + ver
    print(f"\nM12 OS {ver} — {', '.join(platforms)} {'local build' if args.build_only else 'coordinated release'}\n",
          flush=True)
    # A failed or unconfigured native host never increments a version.
    hosts = {}
    for platform, override in (("macos", args.mac_host), ("windows", args.windows_host)):
        if platform in platforms:
            hosts[platform] = remote_builder.target_for(platform, override)
            if not release_resume.has_result(previous, platform):
                remote_builder.preflight(platform, hosts[platform])
    if "android" in platforms:
        env = clean_build_env()
        tools = sdk_tools(cfg)
        expected_version_code(ver, cfg["app"]["android.minapi"])
        native_cache = None if previous is not None else find_native_cache(REPO)
        generated = expected_buildozer_files()
    else:
        keep = {"HOME", "PATH", "LANG", "LANGUAGE", "USER", "LOGNAME", "TERM",
                "VIRTUAL_ENV", "TMPDIR", "TZ"}
        env = {k: v for k, v in os.environ.items() if k in keep or k.startswith("LC_")}
    if "linux" in platforms:
        try:
            python_minor = check_zorin_host()
        except ZorinReleaseError as error:
            raise ReleaseError(str(error)) from error
    if not args.build_only:
        set_version(REPO, current, ver)
    files, changes, ignored = choose_sources()
    if previous is not None:
        release_resume.verify_previous_source(sys.modules[__name__], previous, files)
    required_tools = {"tools/release_linux.py", "tools/release_android.py",
                      "tools/m12os_zorin_launcher.py", "tools/release.py", "tools/remote_builder.py"} | REMOTE_TOOLS
    require(required_tools <= files.keys(), "Missing release architecture tools in approved snapshot")
    if "macos" in platforms:
        require({"utils/macos_aec_bridge.swift", "assets/icons/m12os.icns"} <= files.keys(),
                "Missing Mac native source or icon")
    if "windows" in platforms:
        require("assets/icons/m12os.ico" in files, "Missing Windows icon")
    print("Release source changes:", *(changes or ["(none)"]), sep="\n  ")
    print(f"Ignoring {len(ignored)} unrelated working-tree paths. No personal files staged.")
    output = Path.home() / "Downloads" / ("M12_OS_v" + ver)
    output.mkdir(parents=True, exist_ok=True)
    attempt = Path(tempfile.mkdtemp(prefix="release-", dir=output))
    test_stage = attempt / "test-source"
    for name in files:
        dest = test_stage / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / name, dest)
    run([sys.executable, "-m", "pytest", "-q"], cwd=test_stage, env=env)
    verify_snapshot(files)
    stage = attempt / "android-build"
    stage.mkdir()
    make_stage(files, stage)
    update = attempt / ("M12_OS" + ver.replace(".", "_") + ".zip")
    shipped = make_update_zip(files, stage, update)
    print(f"App Update ZIP (application code and approved assets): {len(shipped)} files", flush=True)
    artifacts = [update]
    deb = None
    snapshot = None
    if previous is not None:
        deb, apk, snapshot = release_resume.reuse_local(
            sys.modules[__name__], previous, attempt, files, ver, cfg, env, tools, generated)
        artifacts.append(deb)
        artifacts.append(apk)
    else:
        if "linux" in platforms:
            try:
                deb = build_zorin_deb(stage, files, [n for n in files if runtime_file(n)],
                                      test_stage / "tools/m12os_zorin_launcher.py", ver,
                                      attempt, env, python_minor)
            except ZorinReleaseError as error:
                raise ReleaseError(str(error)) from error
            artifacts.append(deb)
        if "android" in platforms:
            attach_native_cache(stage, native_cache)
            apk = release_android.build_android(sys.modules[__name__], stage, attempt, ver,
                                                cfg, files, env, tools, generated)
            artifacts.append(apk)
    verify_snapshot(files)
    if hosts:
        if snapshot is None:
            snapshot = attempt / "native-source.zip"
            create_snapshot(test_stage, files, ver, snapshot, lambda n: runtime_file(n)
                            or n in REMOTE_TOOLS or n in {"requirements.txt", "utils/macos_aec_bridge.swift"}
                            or n in DESKTOP_ICON_EXACT)
        for platform, host in hosts.items():
            if release_resume.has_result(previous, platform):
                artifacts.append(release_resume.reuse_native(
                    sys.modules[__name__], remote_builder, previous, attempt, snapshot, platform, ver))
            else:
                artifacts.append(remote_builder.build_remote(platform, host, snapshot, ver, attempt))
    verify_snapshot(files)
    if args.build_only:
        print("\nVerified build-only artifacts:", *map(str, artifacts), sep="\n  ")
        print("No version increment, commit, tag or GitHub publication.")
        return
    require(len(artifacts) == 5 and len({p.name for p in artifacts}) == 5,
            "All four installers and App Update ZIP must be present before publication")
    require(git("rev-parse", "HEAD") == start_head, "Git commit changed during release")
    require(not git("diff", "--cached", "--name-only"), "Git index changed during release")
    new_files, new_changes, _ = choose_sources()
    require(new_files == files and new_changes == changes, "Release inputs changed")
    checksums = attempt / "SHA256SUMS.txt"
    artifact_digests = {p.name: digest(p) for p in artifacts}
    checksums.write_text("".join(f"{artifact_digests[p.name]}  {p.name}\n" for p in artifacts))
    checksums_digest = digest(checksums)
    artifacts.append(checksums)
    print("\nVerified artifacts:")
    for p in artifacts:
        print(f"  {p} ({p.stat().st_size:,} bytes)")
    print("\nGitHub publication will commit ONLY the listed release changes, push the branch,\n"
          "create a draft, verify uploaded asset names/sizes and then publish as Latest.\n"
          "The APK retains the existing debug signing identity; Mac is ad-hoc signed, Windows unsigned. No user data is included.\n"
          "Review the filenames and install-test the native desktop packages before confirming.")
    if input(f"Type PUBLISH {ver} to continue: ").strip() != f"PUBLISH {ver}":
        print("Publication cancelled. Verified files remain in Downloads.")
        return
    verify_snapshot(files)
    require(remote_preflight(tag, ver) == (branch, start_head), "GitHub state changed")
    if changes:
        run(["git", "add", "--", *changes])
        require(git_paths("diff", "--cached", "--name-only") == set(changes),
                "Unexpected staged files; refusing commit")
        run(["git", "commit", "-m", f"Prepare M12 OS {ver}"])
    commit = git("rev-parse", "HEAD")
    # Ensure committed release bytes match the verified build, not altered working files.
    for name in files:
        payload = subprocess.check_output(["git", "show", f"{commit}:{name}"], cwd=REPO)
        require(hashlib.sha256(payload).hexdigest() == files[name],
                f"Committed source differs from verified artifact: {name}")
    require(all(digest(p) == artifact_digests[p.name] for p in artifacts[:-1])
            and digest(checksums) == checksums_digest,
            "Artifact changed before publication")
    run(["git", "push", "origin", "HEAD:refs/heads/" + branch])
    notes = (f"M12 OS {ver}\n\n" + ((args.notes + "\n\n") if args.notes else "") + "Automated regression tests passed. "
             "Android APK signing identity, Linux amd64, macOS arm64, Windows x64 packages and application-only App Update ZIP built.\n"
             "Android: use App Update to install the APK. Zorin: install the .deb with apt. macOS: use the DMG (ad-hoc signed, not notarized). Windows: use the unsigned EXE installer. "
             "The ZIP remains available for source-only desktop App Update. Preserve existing app data.")
    gh("release", "create", tag, *map(str, artifacts), "--draft",
       "--title", f"M12 OS {ver}", "--target", commit, "--notes", notes)
    draft = json.loads(gh("release", "view", tag, "--json",
                          "isDraft,assets,tagName", capture=True))
    expected_sizes = {p.name: p.stat().st_size for p in artifacts}
    require(draft["isDraft"] and draft["tagName"] == tag
            and {a["name"]: a["size"] for a in draft["assets"]} == expected_sizes
            and all(a.get("state", "uploaded") == "uploaded" for a in draft["assets"]),
            "Draft verification failed; draft left unpublished")
    # Verify the bytes actually served by GitHub before publication, not just sizes.
    downloaded = attempt / "github-verification"
    downloaded.mkdir()
    gh("release", "download", tag, "--dir", str(downloaded))
    require(all((downloaded / p.name).is_file() and
                digest(downloaded / p.name) == digest(p) for p in artifacts),
            "GitHub asset hash mismatch; draft left unpublished")
    gh("release", "edit", tag, "--draft=false", "--latest")
    latest = json.loads(gh("release", "view", "--json", "tagName,isDraft,url", capture=True))
    require(latest["tagName"] == tag and not latest["isDraft"],
            "Publication requested but Latest could not be verified")
    print("\nPUBLISHED:", latest["url"])
    print("Install Zorin production: sudo apt install " + shlex.quote(str(deb)))


if __name__ == "__main__":
    try:
        main()
    except (ReleaseError, subprocess.CalledProcessError, OSError, ValueError, EOFError, zipfile.BadZipFile) as error:
        print(f"\nRelease stopped: {error}\nNo unfinished draft is published automatically. "
              "If the failure happened during/after publication, inspect GitHub before retrying.",
              file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nRelease interrupted. Check GitHub for any unfinished draft.", file=sys.stderr)
        sys.exit(130)
