#!/usr/bin/env python3
"""Windows production bootstrap: writable per-user app separate from installed files."""
from __future__ import annotations

import argparse
import ast
import msvcrt
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import runpy
import shutil
import sys
import tempfile

PACKAGE = Path(__file__).resolve().parent
MARKER = "installed-package.json"
SOUNDS = {"data/sounds/reminder.wav", "data/sounds/reminder2.wav"}


def version_tuple(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+\.\d+", value):
        raise ValueError("Invalid M12 OS version")
    return tuple(map(int, value.split(".")))


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def checked_path(root, name):
    raw = PurePosixPath(name)
    if (not raw.parts or raw.is_absolute() or "\\" in name
            or any(p in {".", ".."} or p.startswith(".") for p in raw.parts)
            or str(raw) != name):
        raise ValueError("Unsafe M12 path: " + name)
    path = root
    if path.is_symlink():
        raise ValueError("M12 directory is a symlink: " + str(path))
    for component in raw.parts:
        path /= component
        if path.is_symlink():
            raise ValueError("M12 path is a symlink: " + str(path))
    return path


def allowed_app_file(name):
    p = PurePosixPath(name)
    return name in {"main.py", "config/version.py", *SOUNDS,
                    "assets/icons/m12os.png",
                    "assets/icons/m12os_android_foreground.png",
                    "assets/icons/m12os_android_background.png"} or (
        bool(p.parts) and p.parts[0] in {"screens", "services", "utils", "widgets", "plugins"}
        and p.suffix.lower() in {".py", ".kv", ".png", ".jpg", ".jpeg", ".atlas",
                                 ".wav", ".mp3", ".m4a"}
        and all(part not in {"__pycache__", "backups", "updates", "logs",
                               "current_phone_snapshot", "phone_data_before_restore",
                               "restore_payload", "recovered_m12_data"} for part in p.parts)
    )


def read_version(path):
    if not path.is_file():
        return None
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "VERSION" for t in node.targets
        ):
            value = ast.literal_eval(node.value)
            version_tuple(value)
            return value
    raise ValueError("Missing VERSION in " + str(path))


def atomic_copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=".m12-copy-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as f:
            shutil.copyfileobj(f, out)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def atomic_json(path, obj):
    fd, tmp = tempfile.mkstemp(prefix=".m12-state-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def prepare_application(package, root):
    """Copy only hashed app files; never overwrite existing user data/config."""
    manifest = json.loads((package / "manifest.json").read_text())
    ver, files = manifest["version"], manifest["files"]
    version_tuple(ver)
    if not isinstance(files, dict) or not {"main.py", "config/version.py"} <= files.keys():
        raise ValueError("Invalid packaged M12 manifest")
    for name, expected in files.items():
        src = checked_path(package / "app", name)
        if (not allowed_app_file(name) or not re.fullmatch(r"[a-f0-9]{64}", expected)
                or not src.is_file() or digest(src) != expected):
            raise ValueError("Invalid packaged application file: " + name)
    if read_version(package / "app/config/version.py") != ver:
        raise ValueError("Package manifest version mismatch")
    app = checked_path(root, "app")
    app.mkdir(exist_ok=True, mode=0o700)
    state_path = checked_path(root, MARKER)
    old = json.loads(state_path.read_text()) if state_path.is_file() else {}
    current = read_version(checked_path(app, "config/version.py"))
    if current and version_tuple(current) > version_tuple(ver):
        # A newer desktop source App Update must not be downgraded on launch.
        return app
    if (old.get("version") == ver and old.get("files") == files and current == ver
            and checked_path(app, "main.py").is_file()):
        return app
    # Preflight all target paths before touching any application file.
    for name in files:
        target = checked_path(app, name)
        if target.exists() and not target.is_file():
            raise ValueError("Invalid runtime file: " + name)
    # VERSION is written last. If an interruption occurs, the missing marker
    # causes the next launch to retry. Existing user sounds are never replaced.
    ordered = sorted(files, key=lambda n: n == "config/version.py")
    for name in ordered:
        target = checked_path(app, name)
        if name in SOUNDS and target.exists():
            continue
        atomic_copy(package / "app" / name, target)
    atomic_json(state_path, manifest)
    return app


def import_personal_data(source, app):
    """Explicit local-only migration; copy missing files, never move/overwrite."""
    source = source.expanduser().resolve()
    if not (source / "main.py").is_file() or not (source / "config/version.py").is_file():
        raise ValueError("Import source must be an existing M12 OS application directory")
    if source == app.resolve():
        raise ValueError("Import source is already the production app")
    copied = 0
    data = source / "data"
    if data.is_dir() and not data.is_symlink():
        for directory, dirs, files in os.walk(data, followlinks=False):
            directory = Path(directory)
            dirs[:] = [d for d in dirs if not d.startswith(".")
                       and not (directory / d).is_symlink()
                       and d != "__pycache__"]
            for leaf in files:
                src = directory / leaf
                if src.is_symlink() or not src.is_file() or leaf.startswith("."):
                    continue
                rel = src.relative_to(source).as_posix()
                if rel.startswith("data/sounds/"):
                    continue
                target = checked_path(app, rel)
                if not target.exists():
                    atomic_copy(src, target)
                    copied += 1
    config = source / "config"
    if config.is_dir() and not config.is_symlink():
        for src in sorted(config.glob("*.json")):
            if (src.is_symlink() or not src.is_file() or src.name.startswith(".")
                    or src.name.endswith(".example.json")):
                continue
            target = checked_path(app, "config/" + src.name)
            if not target.exists():
                atomic_copy(src, target)
                copied += 1
    return copied



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--import-from", type=Path)
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    base = Path(os.environ["LOCALAPPDATA"])
    root = base / "M12 OS Production" / "UserData"
    if root.is_symlink():
        raise ValueError("Production runtime directory cannot be a symlink")
    root.mkdir(parents=True, exist_ok=True)
    with checked_path(root, "prepare.lock").open("a+b") as lock:
        lock.seek(0, os.SEEK_END)
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        try:
            app = prepare_application(PACKAGE, root)
            if args.import_from:
                import_personal_data(args.import_from, app)
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
    if args.prepare_only:
        return
    for key in ("PYTHONHOME", "PYTHONUSERBASE", "VIRTUAL_ENV", "PYTHONPATH"):
        os.environ.pop(key, None)
    vendor = str(PACKAGE / "vendor")
    os.environ["PYTHONPATH"] = vendor
    os.environ["PYTHONNOUSERSITE"] = "1"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.chdir(app)
    sys.path[:0] = [str(app), vendor]
    sys.argv = [str(app / "main.py")]
    runpy.run_path(sys.argv[0], run_name="__main__")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        logs = Path(os.environ["LOCALAPPDATA"]) / "M12 OS Production" / "Logs"
        logs.mkdir(parents=True, exist_ok=True)
        with (logs / "production-startup.log").open("a", encoding="utf-8") as f:
            f.write(f"{type(error).__name__}: {error}\n")
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, "M12 OS could not start. See the local production startup log.", "M12 OS", 0x10)
        raise
