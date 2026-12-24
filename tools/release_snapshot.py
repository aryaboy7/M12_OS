"""Verified isolated source snapshots, never user application state."""
from pathlib import Path, PurePosixPath
import hashlib
import json
import re
import shutil
import zipfile

MANIFEST = "release-input.json"
REMOTE_TOOLS = {
    "tools/release_macos.py", "tools/macos_bootstrap.py", "tools/M12OSLauncher.c",
    "tools/release_windows.py", "tools/windows_bootstrap.py",
    "tools/release_snapshot.py",
}


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def digest(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def safe(name):
    p = PurePosixPath(name)
    return bool(p.parts) and not p.is_absolute() and str(p) == name and "\\" not in name and ":" not in name and all(
        not part.startswith(".") and part not in {"__pycache__", "logs", "backups", "updates"} for part in p.parts)


def create_snapshot(root, files, ver, out, allowed):
    selected = {n: h for n, h in files.items() if allowed(n)}
    require(REMOTE_TOOLS <= selected.keys(), "Missing remote tooling")
    manifest = {"version": ver, "files": selected}
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, h in sorted(selected.items()):
            p = root / name
            require(safe(name) and not p.is_symlink() and digest(p) == h,
                    "Snapshot input mismatch: " + name)
            z.write(p, name)
        z.writestr(MANIFEST, json.dumps(manifest, sort_keys=True))
    return manifest


def copy_desktop_source(root, files, ver, app, build, required, runtime_file):
    from release_macos import read_version, SECRETS
    names = {n for n in files if runtime_file(n) or n in required}
    require(required <= names, "Missing desktop build inputs: " + str(sorted(required - names)))
    hashes = {}
    for name in sorted(names):
        p = root / name
        require(safe(name) and p.is_file() and not p.is_symlink() and digest(p) == files[name],
                "Desktop snapshot mismatch: " + name)
        if p.suffix in {".py", ".kv", ".swift", ".txt"}:
            require(not any(pattern.search(p.read_bytes()) for pattern in SECRETS),
                    "Possible embedded secret in " + name)
        target = (app if runtime_file(name) else build) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, target)
        if runtime_file(name):
            hashes[name] = files[name]
    require(read_version((app / "config/version.py").read_bytes()) == ver, "Desktop version mismatch")
    return hashes
