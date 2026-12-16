"""Local, persistent protection of source-tree user files during APK replacement."""
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path, PurePosixPath

USER_DIRS = {"data", "config", "backups"}
CACHE_DIR_NAME = "m12_apk_update_safety"
CODE_SUFFIXES = {".py", ".pyc", ".pyo", ".kv"}


def android_context():
    from jnius import autoclass
    activity = autoclass("org.kivy.android.PythonActivity").mActivity
    if activity is None:
        raise RuntimeError("Android activity unavailable")
    return activity


def native_apk_version():
    activity = android_context()
    info = activity.getPackageManager().getPackageInfo(activity.getPackageName(), 0)
    return str(info.versionName)


def files_root():
    try:
        return Path(str(android_context().getFilesDir().getAbsolutePath()))
    except Exception:
        from android.storage import app_storage_path
        return Path(app_storage_path())


def _sha(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_json(path, value):
    fd, name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _safe_root(base, persistent):
    base, persistent = Path(base).resolve(), Path(persistent).resolve()
    safety = persistent / CACHE_DIR_NAME
    if safety.is_symlink() or base == persistent:
        raise RuntimeError("Cannot locate safe storage outside the extracted app")
    if not base.is_relative_to(persistent) or safety.is_relative_to(base):
        raise RuntimeError("APK backup must be outside the replaceable application directory")
    safety.mkdir(mode=0o700, parents=True, exist_ok=True)
    return base, safety


def _user_path(relative):
    p = PurePosixPath(relative)
    return bool(p.parts and not p.is_absolute() and p.parts[0] in USER_DIRS
                and ".." not in p.parts and "__pycache__" not in p.parts
                and (p.parts[0] != "config" or p.suffix.lower() not in CODE_SUFFIXES))


def _list_files(base):
    for key in sorted(USER_DIRS):
        root = base / key
        if root.is_symlink():
            raise RuntimeError(f"Cannot safely back up symbolic link: {key}")
        if not root.exists():
            continue
        if not root.is_dir():
            raise RuntimeError(f"Unexpected user data path: {key}")
        for directory, dirs, names in os.walk(root, followlinks=False):
            here = Path(directory)
            dirs[:] = [name for name in dirs if name != "__pycache__"]
            for name in dirs:
                if (here / name).is_symlink():
                    raise RuntimeError("Symbolic link in app user data")
            for name in sorted(names):
                path = here / name
                relative = path.relative_to(base).as_posix()
                if not _user_path(relative):
                    continue
                if path.is_symlink() or not path.is_file():
                    raise RuntimeError("Special file in app user data")
                yield relative, path


def prepare_snapshot(base, persistent, target_version):
    """Keep a verified copy in filesDir (not cache or the extracted app)."""
    base, safety = _safe_root(base, persistent)
    snapshot = Path(tempfile.mkdtemp(prefix="snapshot-", dir=safety))
    records = {}
    try:
        for rel, source in _list_files(base):
            dest = snapshot / "files" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            expected = _sha(source)
            shutil.copy2(source, dest)
            if _sha(dest) != expected or _sha(source) != expected:
                raise RuntimeError("User data changed during backup; retry the update")
            records[rel] = expected
        # Refuse a moving snapshot, including newly created files.
        if {rel: _sha(path) for rel, path in _list_files(base)} != records:
            raise RuntimeError("User data changed during backup; retry the update")
        _atomic_json(snapshot / "manifest.json", {
            "target": target_version, "files": records
        })
        _atomic_json(safety / "pending.json", {"snapshot": snapshot.name, "target": target_version})
        return snapshot
    except Exception:
        # This is only a partial copy created by this call, not original user data.
        shutil.rmtree(snapshot, ignore_errors=True)
        raise


def restore_snapshot(base, persistent, installed_version):
    """Restore missing files before application services initialize.

    Existing data wins, even if a previous APK install was cancelled or an
    Android extraction preserves the files. No saved snapshot is deleted.
    """
    base, safety = _safe_root(base, persistent)
    pending = safety / "pending.json"
    if not pending.is_file():
        return 0
    state = json.loads(pending.read_text())
    if state.get("target") != installed_version:
        return 0
    name = state.get("snapshot", "")
    if not isinstance(name, str) or not name.startswith("snapshot-") or Path(name).name != name:
        raise RuntimeError("Invalid APK backup reference")
    snapshot = safety / name
    if snapshot.is_symlink() or not snapshot.is_dir():
        raise RuntimeError("APK backup directory missing")
    manifest = json.loads((snapshot / "manifest.json").read_text())
    if manifest.get("target") != installed_version or not isinstance(manifest.get("files"), dict):
        raise RuntimeError("APK backup manifest invalid")
    records = manifest["files"]
    # Validate every file before restoring any of them.
    for rel, expected in records.items():
        source = snapshot / "files" / rel
        if (not _user_path(rel) or source.is_symlink() or not source.is_file()
                or not source.resolve().is_relative_to(snapshot.resolve())
                or _sha(source) != expected):
            raise RuntimeError("APK backup verification failed")
    restored = 0
    for rel, expected in records.items():
        source, dest = snapshot / "files" / rel, base / rel
        if dest.is_symlink() or any(p.is_symlink() for p in dest.parents if p != base):
            raise RuntimeError("Cannot restore through a symbolic link")
        if dest.exists():
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".m12-restore-", dir=dest.parent)
        os.close(fd)
        try:
            shutil.copy2(source, name)
            if _sha(Path(name)) != expected:
                raise RuntimeError("Restored file did not match the backup")
            # Never replace an existing file that appeared after the initial check.
            if not dest.exists():
                os.replace(name, dest)
                restored += 1
        finally:
            Path(name).unlink(missing_ok=True)
    os.replace(pending, snapshot / "completed.json")
    return restored


def restore_on_android_startup(base):
    from kivy.utils import platform
    if platform != "android":
        return 0
    # No pending snapshot means this is a normal launch. Avoid changing
    # legacy startup behavior unless there is a restore to process.
    try:
        persistent = files_root()
    except Exception:
        # p4a normally extracts into files/app. On a normal startup, an
        # unavailable Activity must not prevent running the original app.
        base = Path(base).resolve()
        if base.name != "app":
            raise
        persistent = base.parent
    if not (persistent / CACHE_DIR_NAME / "pending.json").is_file():
        return 0
    from config.version import VERSION
    installed = native_apk_version()
    if installed != VERSION:
        return 0
    return restore_snapshot(base, persistent, installed)
