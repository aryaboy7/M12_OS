#!/usr/bin/python3
"""Installed M12 OS launcher: user-owned app runtime, system-owned vendor code."""
from __future__ import annotations

import argparse
import ast
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import tempfile

PACKAGE = Path("/usr/lib/m12os")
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
    parser.add_argument("--import-from", type=Path,
                        help="Explicitly copy missing personal data from existing M12 checkout (local only)")
    parser.add_argument("--prepare-only", action="store_true", help="Prepare data/app without opening M12")
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("Run M12 OS as your normal desktop user, not root")
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share").expanduser()
    if not base.is_absolute():
        parser.error("XDG_DATA_HOME must be absolute")
    root = base / "m12os-production"
    if root.is_symlink():
        parser.error("Production application directory cannot be a symlink")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.stat().st_uid != os.getuid():
        parser.error("Production directory must belong to the current user")
    os.chmod(root, 0o700)
    os.umask(0o077)
    try:
        lock_path = checked_path(root, "prepare.lock")
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            app = prepare_application(PACKAGE, root)
            if args.import_from:
                print(f"Imported {import_personal_data(args.import_from, app)} missing local data files.", flush=True)
        if args.prepare_only:
            print("M12 OS production application prepared:", app)
            return
        env = dict(os.environ)
        if env.get("VIRTUAL_ENV"):
            venv_bin = str(Path(env["VIRTUAL_ENV"]) / "bin")
            env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep)
                                          if p != venv_bin)
        for key in ("PYTHONHOME", "VIRTUAL_ENV", "PYTHONPATH", "PYTHONUSERBASE"):
            env.pop(key, None)
        env["PYTHONPATH"] = str(PACKAGE / "vendor")
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        os.chdir(app)
        os.execve("/usr/bin/python3", ["/usr/bin/python3", str(app / "main.py")], env)
    except (OSError, ValueError, SyntaxError) as exc:
        parser.exit(1, "M12 OS production startup stopped: " + str(exc) + "\n")


if __name__ == "__main__":
    main()
