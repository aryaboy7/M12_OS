#!/usr/bin/env python3
"""Build a verified arm64 M12 OS .app and DMG from an existing release tag."""
from __future__ import annotations

import argparse
import ast
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path, PurePosixPath
import platform
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
GITHUB = "aryaboy7/M12_OS"
RUNTIME_DIRS = {"screens", "services", "utils", "widgets", "plugins"}
RUNTIME_EXTS = {".py", ".kv", ".png", ".jpg", ".jpeg", ".atlas", ".wav", ".mp3", ".m4a"}
EXACT = {"main.py", "config/version.py", "data/sounds/reminder.wav", "data/sounds/reminder2.wav",
         "assets/icons/m12os.png", "assets/icons/m12os_android_foreground.png",
         "assets/icons/m12os_android_background.png"}
REQUIRED = EXACT | {"assets/icons/m12os.icns", "requirements.txt",
                    "utils/macos_aec_bridge.swift"}
BLOCKED = {"__pycache__", "backups", "updates", "logs", "current_phone_snapshot",
           "phone_data_before_restore", "restore_payload", "recovered_m12_data"}
SECRETS = (re.compile(rb"\bsk-(?:proj-|ant-api\d+-)?[A-Za-z0-9_-]{35,}\b"),
           re.compile(rb"\b(?:ghp_|github_pat_)[A-Za-z0-9_]{25,}\b"),
           re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"))
MACHO = {b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf",
         b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",
         b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca"}


class ReleaseError(RuntimeError):
    pass


def require(ok, message):
    if not ok:
        raise ReleaseError(message)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def run(args, *, cwd=None, env=None, capture=False):
    res = subprocess.run([str(a) for a in args], cwd=cwd, env=env, check=True,
                         stdout=subprocess.PIPE if capture else sys.stderr, text=True)
    return res.stdout.strip() if capture else None


def build_env():
    # No OpenAI/Spotify/GitHub keys or development Python loader variables.
    permitted = {"HOME", "PATH", "LANG", "LANGUAGE", "USER", "LOGNAME", "TERM", "TMPDIR",
                 "TZ", "DEVELOPER_DIR"}
    return {k: v for k, v in os.environ.items() if k in permitted or k.startswith("LC_")}


def safe_name(name):
    p = PurePosixPath(name)
    return (bool(p.parts) and not p.is_absolute() and "\\" not in name
            and str(p) == name and all(not x.startswith(".") and x not in BLOCKED
                                       for x in p.parts))


def runtime_file(name):
    if not safe_name(name):
        return False
    p = PurePosixPath(name)
    return name in EXACT or (p.parts[0] in RUNTIME_DIRS and p.suffix.lower() in RUNTIME_EXTS)


def git(repo, *args):
    return run(["git", *args], cwd=repo, capture=True)


def gh(*args):
    # GitHub CLI uses the user's authenticated session rather than embedding credentials.
    return run(["gh", *args], capture=True)


def published_release(tag):
    info = json.loads(gh("release", "view", tag, "--repo", GITHUB,
                         "--json", "tagName,isDraft,isPrerelease,assets"))
    require(info["tagName"] == tag and not info["isDraft"] and not info["isPrerelease"],
            "The matching shared M12 OS release must already be published")
    return info


def check_tag(repo):
    origin = git(repo, "remote", "get-url", "origin")
    require(origin.rstrip("/") in {f"https://github.com/{GITHUB}.git", f"https://github.com/{GITHUB}",
                                   f"git@github.com:{GITHUB}.git", f"ssh://git@github.com/{GITHUB}.git"},
            "Unexpected GitHub repository")
    require(not git(repo, "status", "--porcelain"), "Use the clean production Git worktree")
    tag = git(repo, "describe", "--tags", "--exact-match", "HEAD")
    require(re.fullmatch(r"M12_OS\d+\.\d+\.\d+", tag), "Checkout an existing M12 OS release tag")
    ver = tag.removeprefix("M12_OS")
    head = git(repo, "rev-parse", "HEAD")
    refs = git(repo, "ls-remote", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
    remote = dict((ref, commit) for commit, ref in (ln.split() for ln in refs.splitlines()))
    require(remote.get(f"refs/tags/{tag}^{{}}", remote.get(f"refs/tags/{tag}")) == head,
            "GitHub tag does not match the local commit")
    published_release(tag)
    return ver, tag, head


def read_version(raw):
    tree = ast.parse(raw)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "VERSION"
                                                 for t in node.targets):
            return ast.literal_eval(node.value)
    raise ReleaseError("Missing VERSION in config/version.py")


def extract_reviewed_source(repo, head, ver, app, build):
    """Read only permitted Git blobs from the exact tag, never local user files."""
    listing = subprocess.check_output(["git", "ls-tree", "-r", "-z", head], cwd=repo)
    entries = {}
    for row in listing.split(b"\x00"):
        if not row:
            continue
        metadata_bytes, name_bytes = row.split(b"\t", 1)
        mode, kind, oid = metadata_bytes.decode().split()
        name = os.fsdecode(name_bytes)
        if runtime_file(name) or name in REQUIRED:
            require(safe_name(name) and kind == "blob" and mode in {"100644", "100755"},
                    "Unexpected source entry: " + name)
            entries[name] = oid
    missing = REQUIRED - entries.keys()
    require(not missing, "Published source is missing required macOS files: " + ", ".join(sorted(missing)))
    hashes = {}
    for name, oid in sorted(entries.items()):
        data = subprocess.check_output(["git", "cat-file", "blob", oid], cwd=repo)
        if PurePosixPath(name).suffix in {".py", ".kv", ".swift", ".txt"}:
            require(not any(p.search(data) for p in SECRETS), "Possible embedded secret in " + name)
        target = (app if runtime_file(name) else build) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if runtime_file(name):
            hashes[name] = hashlib.sha256(data).hexdigest()
    require(read_version((app / "config/version.py").read_bytes()) == ver,
            "Source version and published tag disagree")
    return hashes


def require_tools():
    require(sys.platform == "darwin" and platform.machine() == "arm64",
            "Run this on an Apple Silicon Mac")
    for name in ("uv", "clang", "swiftc", "codesign", "otool", "install_name_tool", "hdiutil"):
        require(shutil.which(name), f"Required tool missing: {name}")


def install_python(resources, work, env):
    managed = work / "managed-python"
    python_env = dict(env, UV_PYTHON_INSTALL_DIR=str(managed), UV_PYTHON_INSTALL_BIN="0")
    run(["uv", "--no-config", "python", "install", "--no-bin", "3.12"], cwd=work, env=python_env)
    interpreter = Path(run(["uv", "--no-config", "python", "find", "--managed-python", "3.12"],
                           cwd=work, env=python_env, capture=True)).resolve()
    require(interpreter.is_relative_to(managed.resolve()), "uv selected a Python outside the clean build")
    base = Path(run([interpreter, "-I", "-c", "import sys;print(sys.base_prefix)"],
                    cwd=work, env=env, capture=True)).resolve()
    require(base.is_relative_to(managed.resolve()), "Python base prefix is outside the clean build")
    target = resources / "Python"
    shutil.copytree(base, target, symlinks=True)
    for item in target.rglob("*"):
        if item.is_symlink():
            require(item.resolve().is_relative_to(target.resolve()),
                    "Python runtime contains an external symlink: " + item.name)
    bundled = target / "bin/python3.12"
    require(bundled.is_file(), "Portable Python executable missing")
    require(run([bundled, "-I", "-c", "import platform;print(platform.machine())"], env=env,
                capture=True) == "arm64", "Portable Python is not arm64")
    return target, bundled, base


def requirement_lines(path):
    lines = []
    for line in path.read_text().splitlines():
        value = line.split(" #", 1)[0].strip()
        if not value or value.startswith("#"):
            continue
        require(re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:\[|[\s<>=!~;]|$)", value)
                and "@" not in value and "://" not in value and "\\" not in value,
                "Only ordinary named PyPI dependencies are allowed in requirements.txt")
        lines.append(value)
    return lines


def dependency_roots(app, requirements):
    """Use declared requirements and installed packages referenced by app imports."""
    lines = requirement_lines(requirements)
    declared = {re.match(r"[A-Za-z0-9._-]+", line).group().lower().replace("_", "-")
                for line in lines}
    imports = set()
    for source in app.rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_bytes())):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                imports.add(node.module.split(".")[0])
    own = {p.name for p in app.iterdir()}
    exclude = set(sys.stdlib_module_names) | own | {
        "android", "jnius", "android_permissions", "win32api", "win32gui", "win32com",
        "win32con", "winsound", "dbus", "gi", "picamera", "cv2",
    }
    mapping = metadata.packages_distributions()
    extra = set()
    for name in imports - exclude:
        for dist in mapping.get(name, []):
            normalized = dist.lower().replace("_", "-")
            if normalized not in declared and re.fullmatch(r"[a-z0-9][a-z0-9.-]*", normalized):
                extra.add(normalized)
    return lines + sorted(extra)


def install_vendor(app, resources, bundled, build, work, env):
    vendor = resources / "vendor"
    requirements = work / "macos-requirements.txt"
    requirements.write_text("\n".join(dependency_roots(app, build / "requirements.txt")) + "\n")
    run(["uv", "--no-config", "pip", "install", "--python", bundled, "--target", vendor,
         "--only-binary", ":all:", "--index-url", "https://pypi.org/simple", "-r", requirements],
        cwd=work, env=env)
    if (vendor / "bin").is_dir():
        shutil.rmtree(vendor / "bin")
    for item in vendor.rglob("*"):
        require(not item.is_symlink() or item.resolve().is_relative_to(vendor.resolve()),
                "External dependency symlink: " + item.name)
    require(not any(vendor.glob("*.dist-info/direct_url.json")), "Unexpected direct URL dependency metadata")
    inventory = run([bundled, "-I", "-c",
                     "import importlib.metadata as m,json,sys;"
                     "print(json.dumps(sorted((d.metadata['Name'],d.version) "
                     "for d in m.distributions(path=[sys.argv[1]]))))", vendor],
                    cwd=work, env=env, capture=True)
    (resources / "python-dependencies.json").write_text(inventory + "\n")


def bundle_info(ver):
    major, minor, patch = map(int, ver.split("."))
    return {
        "CFBundleIdentifier": "com.m12os.m12os",
        "CFBundleName": "M12 OS",
        "CFBundleDisplayName": "M12 OS",
        "CFBundlePackageType": "APPL",
        "CFBundleExecutable": "M12OS",
        "CFBundleIconFile": "m12os.icns",
        "CFBundleShortVersionString": ver,
        "CFBundleVersion": str(major * 10000 + minor * 100 + patch + 1),
        "NSHighResolutionCapable": True,
        "NSCameraUsageDescription": "M12 OS uses your camera to attach photos to AI questions.",
        "NSMicrophoneUsageDescription": "M12 OS uses your microphone for voice conversations.",
        "NSAppleEventsUsageDescription": "M12 OS uses Apple Events for requested desktop integrations.",
        "NSBluetoothAlwaysUsageDescription": "M12 OS uses Bluetooth for audio device features.",
    }


def build_native(contents, resources, python_home, build, env):
    macos = contents / "MacOS"
    macos.mkdir()
    launcher = macos / "M12OS"
    run(["clang", "-arch", "arm64", "-O2", "-I", python_home / "include/python3.12",
         HERE / "M12OSLauncher.c", "-L", python_home / "lib", "-lpython3.12",
         "-Wl,-rpath,@executable_path/../Resources/Python/lib", "-o", launcher], env=env)
    links = run(["otool", "-L", launcher], env=env, capture=True).splitlines()[1:]
    python_links = [line.strip().split(" (", 1)[0] for line in links if "libpython3.12" in line]
    require(len(python_links) == 1, "Embedded launcher is not linked to exactly one bundled Python dylib")
    expected = "@rpath/libpython3.12.dylib"
    if python_links[0] != expected:
        run(["install_name_tool", "-change", python_links[0], expected, launcher], env=env)
    native = resources / "native"
    native.mkdir()
    swift = native / "macos_aec_bridge.swift"
    shutil.copy2(build / "utils/macos_aec_bridge.swift", swift)
    run(["swiftc", str(swift), "-framework", "AVFoundation", "-o",
         native / ".m12_mac_aec_bridge"], env=env)
    shutil.copy2(HERE / "macos_bootstrap.py", resources / "bootstrap.py")
    return launcher


def macho(path):
    if path.is_symlink() or not path.is_file():
        return False
    if not (path.suffix in {".so", ".dylib"} or path.stat().st_mode & 0o111):
        return False
    with path.open("rb") as f:
        return f.read(4) in MACHO


LOAD_DYLIB_COMMANDS = {
    "LC_LOAD_DYLIB", "LC_LOAD_WEAK_DYLIB", "LC_REEXPORT_DYLIB",
    "LC_LOAD_UPWARD_DYLIB", "LC_LAZY_LOAD_DYLIB",
}


def macho_load_commands(output):
    """Parse IDs, dependencies and RPATHs separately from otool -l.

    otool -L lists a dylib's own ID as its first line; it is not a load.
    Deduplicate commands across the slices of a universal binary.
    """
    records = []
    command = None
    for line in output.splitlines():
        value = line.strip()
        if value.startswith("Load command "):
            command = None
        elif value.startswith("cmd "):
            command = value.split(None, 1)[1]
        elif ((command == "LC_RPATH" and value.startswith("path "))
              or (command in LOAD_DYLIB_COMMANDS | {"LC_ID_DYLIB"}
                  and value.startswith("name "))):
            name = value.split(None, 1)[1].split(" (offset ", 1)[0]
            record = (command, name)
            if record not in records:
                records.append(record)
    return records


def system_link(name):
    return name in {"/usr/lib", "/System/Library"} or name.startswith(("/usr/lib/", "/System/Library/"))


def relative_loader_path(image, target):
    return "@loader_path/" + os.path.relpath(target, image.parent)


def resolve_bundled_absolute(name, app, python_home, original_base, ids, directory=False):
    """Only rewrite a path when its actual copied target is inside this app."""
    raw = Path(name)
    candidates = []
    if raw.is_relative_to(original_base):
        candidates.append(python_home / raw.relative_to(original_base))
    if raw.is_relative_to(app):
        candidates.append(raw)
    if not directory:
        candidates.extend(ids.get(name, ()))
    candidates = {p.resolve() for p in candidates
                  if p.resolve().is_relative_to(app.resolve())
                  and (p.is_dir() if directory else p.is_file())}
    require(len(candidates) <= 1, "Ambiguous bundled Mach-O target: " + name)
    if not candidates:
        return None
    target = candidates.pop()
    require(directory or macho(target), "Not a Mach-O library in the bundle: " + name)
    return target


def bundle_macho(path, app):
    """Return a real Mach-O file inside the bundle, including safe symlink targets."""
    path = path.resolve()
    return path if path.is_relative_to(app.resolve()) and macho(path) else None


def bundle_directory_for_rpath(name, image, app, python_home, original_base, ids):
    if name.startswith("@loader_path/"):
        target = image.parent / name.removeprefix("@loader_path/")
    elif name == "@loader_path":
        target = image.parent
    elif name.startswith("@executable_path/"):
        target = app / "Contents/MacOS" / name.removeprefix("@executable_path/")
    elif name == "@executable_path":
        target = app / "Contents/MacOS"
    elif name.startswith("/") and not system_link(name):
        return resolve_bundled_absolute(name, app, python_home, original_base, ids, directory=True)
    else:
        return None
    target = target.resolve()
    return target if target.is_dir() and target.is_relative_to(app.resolve()) else None


def dependencies_after_rpath_removal(image, records, removed, app, python_home, original_base, ids):
    """Prove direct @rpath loads survive removal of a wheel's stale search paths.

    A search path is not a library load. Never bind to a developer's machine,
    and never guess a dependency from the basename of an unrelated dylib.
    """
    kept = {name for command, name in records if command == "LC_RPATH"} - removed
    args = []
    for name in sorted({name for command, name in records
                        if command in LOAD_DYLIB_COMMANDS and name.startswith("@rpath/")}):
        suffix = name.removeprefix("@rpath/")
        # A retained RPATH that resolves within the bundle (or to Apple system
        # libraries, which can live in the dyld shared cache) is already safe.
        safe = False
        for rpath in kept:
            if system_link(rpath) and system_link(os.path.normpath(os.path.join(rpath, suffix))):
                safe = True
                break
            directory = bundle_directory_for_rpath(rpath, image, app, python_home, original_base, ids)
            if directory is not None and bundle_macho(directory / suffix, app) is not None:
                safe = True
                break
        if safe:
            continue
        # If the old wheel search root was used, resolve the exact referenced
        # install ID from the copied wheel; an exact @rpath ID is also valid.
        candidates = set(ids.get(name, ()))
        for old in removed:
            candidates.update(ids.get(os.path.normpath(os.path.join(old, suffix)), ()))
        candidates = {p for candidate in candidates if (p := bundle_macho(candidate, app)) is not None}
        require(len(candidates) == 1,
                "Cannot safely remove wheel RPATH: unresolved or ambiguous dependency "
                + name + " in " + str(image))
        args.extend(("-change", name, relative_loader_path(image, candidates.pop())))
    return args


def relocation_arguments(image, records, app, python_home, original_base, ids):
    """Return explicit install_name_tool changes; never whitelist build paths."""
    args = []
    old_ids = [name for command, name in records
               if command == "LC_ID_DYLIB" and name.startswith("/") and not system_link(name)]
    if old_ids:
        # An ID belongs to the dylib being inspected. Only change its self ID;
        # actual references from other files are handled independently below.
        args.extend(["-id", "@rpath/" + image.name])
    rpaths = {name for cmd, name in records if cmd == "LC_RPATH"}
    added = set()
    changed_loads = set()
    stale_wheel_rpaths = set()
    vendor = (app / "Contents/Resources/vendor").resolve()
    for command, name in records:
        if not name.startswith("/") or system_link(name) or command == "LC_ID_DYLIB":
            continue
        if command in LOAD_DYLIB_COMMANDS:
            if name in changed_loads:
                continue
            changed_loads.add(name)
            target = resolve_bundled_absolute(name, app, python_home, original_base, ids)
            require(target is not None, "Nonportable native library dependency: " + name)
            args.extend(["-change", name, relative_loader_path(image, target)])
        elif command == "LC_RPATH":
            target = resolve_bundled_absolute(name, app, python_home, original_base, ids,
                                              directory=True)
            if target is None:
                # Wheels can retain absolute CI search directories after their
                # actual dependencies were delocated. Remove these commands
                # rather than whitelisting paths that do not exist in the app.
                require(image.resolve().is_relative_to(vendor),
                        "Nonportable native library search path: " + name)
                stale_wheel_rpaths.add(name)
                args.extend(["-delete_rpath", name])
                continue
            new = relative_loader_path(image, target)
            if new in rpaths or new in added:
                args.extend(["-delete_rpath", name])
            else:
                args.extend(["-rpath", name, new])
                added.add(new)
    if stale_wheel_rpaths:
        args.extend(dependencies_after_rpath_removal(
            image, records, stale_wheel_rpaths, app, python_home, original_base, ids))
        print("Removing obsolete wheel search paths:", image.name,
              ", ".join(sorted(stale_wheel_rpaths)), flush=True)
    return args


def relocate_bundle_libraries(app, python_home, original_base, env):
    """Replace known build-directory paths with bundle-relative load paths."""
    images = [p for p in sorted(app.rglob("*")) if macho(p)]
    records = {p: macho_load_commands(run(["otool", "-l", p], env=env, capture=True))
               for p in images}
    ids = {}
    for path, commands in records.items():
        for command, name in commands:
            if command == "LC_ID_DYLIB" and not system_link(name):
                ids.setdefault(name, set()).add(path)
    plans = {path: relocation_arguments(path, commands, app, python_home, original_base, ids)
             for path, commands in records.items()}
    changed = 0
    for path, args in plans.items():
        if args:
            run(["install_name_tool", *args, path], env=env)
            changed += 1
    # Read the rewritten Mach-O metadata, rather than trusting the command exit
    # code. Verify both install IDs and actual load/search paths before signing.
    for path in images:
        commands = macho_load_commands(run(["otool", "-l", path], env=env, capture=True))
        for kind, name in commands:
            require(not name.startswith("/") or system_link(name),
                    "Remaining nonportable Mach-O " + kind + ": " + name)
    print(f"Relocated {changed} Mach-O files; absolute build paths rejected.", flush=True)


def sign_bundle(app, resources, env, identity="-"):
    # Sign code from the inside out. No entitlements or private signing keys are
    # copied into the product. Local ad-hoc signing is not Apple notarization.
    for path in sorted(app.rglob("*")):
        if not macho(path):
            continue
        links = run(["otool", "-L", path], env=env, capture=True).splitlines()
        for line in links[1:]:
            # Fat binaries repeat the architecture header. Only inspect
            # the indented dylib records, not the absolute binary filename.
            if not line.startswith(("\t", " ")) or "compatibility version" not in line:
                continue
            link = line.strip().split(" (", 1)[0]
            if link.startswith("/"):
                require(link.startswith(("/usr/lib/", "/System/Library/")),
                        "Nonportable native library link: " + link)
        run(["codesign", "--force", "--sign", identity, "--timestamp=none", path], env=env)
    # Any bundled framework directory must be signed after its inner files.
    for directory in sorted((p for p in app.rglob("*") if p.is_dir() and not p.is_symlink()
                             and p.suffix in {".framework", ".app", ".xpc"}),
                            key=lambda p: len(p.parts), reverse=True):
        run(["codesign", "--force", "--sign", identity, "--timestamp=none", directory], env=env)
    native = resources / "native"
    (native / "manifest.json").write_text(json.dumps(
        {name: sha(native / name) for name in ("macos_aec_bridge.swift", ".m12_mac_aec_bridge")},
        sort_keys=True) + "\n")
    run(["codesign", "--force", "--sign", identity, "--timestamp=none", app], env=env)
    run(["codesign", "--verify", "--deep", "--strict", app], env=env)


def verify_app(app, ver, hashes, env):
    resources = app / "Contents/Resources"
    with (app / "Contents/Info.plist").open("rb") as f:
        info = plistlib.load(f)
    require(info["CFBundleShortVersionString"] == ver and info["CFBundleIdentifier"] == "com.m12os.m12os",
            "Mac bundle identity/version mismatch")
    observed = {p.relative_to(resources / "app").as_posix()
                for p in (resources / "app").rglob("*") if p.is_file()}
    require(observed == set(hashes), "Unexpected or missing macOS application files")
    for name, expected in hashes.items():
        require(sha(resources / "app" / name) == expected, "Packaged Mac source mismatch: " + name)
    manifest = json.loads((resources / "native/manifest.json").read_text())
    for name, expected in manifest.items():
        require(sha(resources / "native" / name) == expected, "Packaged AEC helper hash mismatch")
    require((resources / "m12os.icns").is_file(), "Mac icon missing")
    run(["codesign", "--verify", "--deep", "--strict", app], env=env)


def publish(repo, tag, head, dmg, checksum):
    require(check_tag(repo)[1:] == (tag, head), "Source or release tag changed")
    info = published_release(tag)
    names = {a["name"] for a in info["assets"]}
    require(not names & {dmg.name, checksum.name}, "Mac assets already exist; refusing overwrite")
    expected = {dmg.name: sha(dmg), checksum.name: sha(checksum)}
    print("Uploading the two Mac assets to the existing release; Android/Zorin assets are unchanged.")
    run(["gh", "release", "upload", tag, dmg, checksum, "--repo", GITHUB])
    fresh = published_release(tag)
    actual = {a["name"]: a["size"] for a in fresh["assets"]}
    require(actual.get(dmg.name) == dmg.stat().st_size and actual.get(checksum.name) == checksum.stat().st_size,
            "GitHub asset size verification failed; inspect release without overwriting")
    with tempfile.TemporaryDirectory(prefix="m12-mac-verify-") as verified:
        run(["gh", "release", "download", tag, "--repo", GITHUB, "--dir", verified,
             "--pattern", dmg.name, "--pattern", checksum.name])
        require(all(sha(Path(verified) / name) == digest for name, digest in expected.items()),
                "GitHub Mac asset bytes differ; inspect release")
    print("PUBLISHED:", f"https://github.com/{GITHUB}/releases/tag/{tag}")


def build_mac(ver, work, populate):
    require_tools()
    env = build_env()
    print(f"M12 OS {ver} — Apple Silicon production release", flush=True)
    print("Build directory:", work, flush=True)
    disk_root = work / "disk-image"
    app = disk_root / "M12 OS.app"
    contents = app / "Contents"
    resources = contents / "Resources"
    resources.mkdir(parents=True)
    build = work / "build-inputs"
    hashes = populate(resources / "app", build)
    (resources / "manifest.json").write_text(json.dumps({"version": ver, "files": hashes},
                                                         sort_keys=True) + "\n")
    shutil.copy2(build / "assets/icons/m12os.icns", resources / "m12os.icns")
    with (contents / "Info.plist").open("wb") as f:
        plistlib.dump(bundle_info(ver), f)
    python_home, bundled, original_base = install_python(resources, work, env)
    install_vendor(resources / "app", resources, bundled, build, work, env)
    launcher = build_native(contents, resources, python_home, build, env)
    relocate_bundle_libraries(app, python_home, original_base, env)
    # The smoke test must not accidentally use the original managed runtime.
    (work / "managed-python").rename(work / "managed-python-disabled")
    sign_bundle(app, resources, env)
    smoke_env = dict(env, KIVY_HOME=str(work / "kivy-smoke"), KIVY_NO_ARGS="1")
    run([launcher, "--smoke-test"], cwd=work, env=smoke_env)
    verify_app(app, ver, hashes, env)
    (disk_root / "Applications").symlink_to("/Applications")
    dmg = work / f"M12_OS-{ver}-macos-arm64.dmg"
    run(["hdiutil", "create", "-volname", f"M12 OS {ver}", "-srcfolder", disk_root,
         "-format", "UDZO", dmg], env=env)
    run(["hdiutil", "verify", dmg], env=env)
    mount = work / "verified-image"
    mount.mkdir()
    run(["hdiutil", "attach", "-readonly", "-nobrowse", "-mountpoint", mount, dmg], env=env)
    try:
        verify_app(mount / "M12 OS.app", ver, hashes, env)
    finally:
        run(["hdiutil", "detach", mount], env=env)
    checksum = work / "SHA256SUMS-macos-arm64.txt"
    checksum.write_text(f"{sha(dmg)}  {dmg.name}\n")
    return dmg, checksum


def build_snapshot(snapshot, files, ver, work):
    from release_snapshot import copy_desktop_source
    return build_mac(ver, work, lambda app, build: copy_desktop_source(
        snapshot, files, ver, app, build, REQUIRED, runtime_file))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--build-only", action="store_true", help="Build and verify without GitHub upload")
    args = parser.parse_args()
    require_tools()
    for tool in ("git", "gh"):
        require(shutil.which(tool), f"Required tool missing: {tool}")
    repo = args.repo.expanduser().resolve()
    ver, tag, head = check_tag(repo)
    downloads = Path.home() / "Downloads" / ("M12_OS_Mac_v" + ver)
    downloads.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="mac-release-", dir=downloads))
    dmg, checksum = build_mac(ver, work, lambda app, build: extract_reviewed_source(
        repo, head, ver, app, build))
    print("\nVerified local Mac installer:", dmg)
    print("Open the DMG:", "open " + shlex.quote(str(dmg)))
    print("The app is ad-hoc signed for local testing, NOT Developer ID signed or notarized.")
    print("Install from the locally built DMG and test Camera, Gallery, Voice and Stop Voice.")
    print("If successful, publish the Mac DMG and separate checksum to the existing GitHub release.")
    if args.build_only:
        return
    expected = sha(dmg), sha(checksum)
    if input(f"After testing, type PUBLISH MAC {ver} to upload (Enter to leave local): ").strip() == f"PUBLISH MAC {ver}":
        require((sha(dmg), sha(checksum)) == expected, "Mac artifact changed after verification")
        publish(repo, tag, head, dmg, checksum)
    else:
        print("Publication cancelled; verified local files remain in Downloads.")


if __name__ == "__main__":
    try:
        main()
    except (ReleaseError, subprocess.CalledProcessError, ValueError, OSError, EOFError) as error:
        print(f"Mac release stopped: {error}\nNo existing GitHub assets are overwritten.", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("Mac release interrupted. Check GitHub if publication had started.", file=sys.stderr)
        sys.exit(130)
