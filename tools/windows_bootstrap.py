#!/usr/bin/env python3
"""Windows production bootstrap: writable per-user app separate from installed files."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import runpy
import shutil
import sys
import tempfile
import traceback
from contextlib import ExitStack

PACKAGE = Path(__file__).resolve().parent
MARKER = "installed-package.json"
SOUNDS = {"data/sounds/reminder.wav", "data/sounds/reminder2.wav"}
# uv --target places Kivy's Windows DLLs here, NOT under sys.prefix/share.
# These exact directories were confirmed in the installed v0.5.18 package.
GRAPHICS_DLLS = {
    "sdl2": ("SDL2.dll", "SDL2_image.dll", "SDL2_mixer.dll", "SDL2_ttf.dll"),
    "glew": ("glew32.dll",),
    "angle": ("libEGL.dll", "libGLESv2.dll"),
}


def graphics_directories(package):
    """Verify the private, bundled DLL directories before changing search paths."""
    vendor = checked_path(package, "vendor")
    result = []
    for group, names in GRAPHICS_DLLS.items():
        directory = checked_path(vendor, f"share/{group}/bin")
        if not directory.is_dir():
            raise RuntimeError("Missing bundled graphics directory: " + str(directory))
        for name in names:
            path = checked_path(directory, name)
            if not path.is_file():
                raise RuntimeError("Missing bundled graphics DLL: " + str(path))
        result.append(directory.resolve())
    return result


def register_graphics_dlls(package, stack):
    """M12-013: register Kivy DLLs for this process before any Kivy import.

    Keep each AddDllDirectory handle alive throughout application execution.
    PATH also supports dependencies which use the traditional Windows loader.
    Never change the user's registry, global PATH or development environment.
    """
    directories = graphics_directories(package)
    for directory in directories:
        handle = os.add_dll_directory(str(directory))
        stack.callback(handle.close)
    # Match the successful interactive diagnosis: angle, glew, sdl2, then PATH.
    previous = os.environ.get("PATH", "")
    os.environ["PATH"] = os.pathsep.join(
        [str(d) for d in reversed(directories)] + ([previous] if previous else []))
    return directories


def initialize_runtime(package, stack, app=None):
    for key in ("PYTHONHOME", "PYTHONUSERBASE", "VIRTUAL_ENV", "PYTHONPATH"):
        os.environ.pop(key, None)
    vendor = str(checked_path(package, "vendor"))
    os.environ["PYTHONPATH"] = vendor
    os.environ["PYTHONNOUSERSITE"] = "1"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    register_graphics_dlls(package, stack)
    sys.path[:0] = ([str(app)] if app is not None else []) + [vendor]


def interactive_window_station():
    """The Windows SSH service may have no visible desktop or OpenGL context."""
    import ctypes
    from ctypes import wintypes

    class Flags(ctypes.Structure):
        _fields_ = [("fInherit", wintypes.BOOL), ("fReserved", wintypes.BOOL),
                    ("dwFlags", wintypes.DWORD)]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    station = user32.GetProcessWindowStation
    station.argtypes = []
    station.restype = wintypes.HANDLE
    get_info = user32.GetUserObjectInformationW
    get_info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                         wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    get_info.restype = wintypes.BOOL
    handle = station()
    flags = Flags()
    needed = wintypes.DWORD()
    return bool(handle and get_info(handle, 1, ctypes.byref(flags), ctypes.sizeof(flags),
                                    ctypes.byref(needed)) and flags.dwFlags & 1)


def verify_graphics(package):
    """Exercise the real bundled loader; create a window if a desktop is visible."""
    import ctypes
    with ExitStack() as stack:
        initialize_runtime(package, stack)
        directories = graphics_directories(package)
        # Loading every named native library and the actual compiled SDL2
        # Kivy window provider catches broken native dependencies without
        # requiring an interactive desktop in an SSH build session.
        loaded = []
        for directory, names in zip(directories, GRAPHICS_DLLS.values()):
            for name in names:
                loaded.append(ctypes.WinDLL(str(directory / name)))
        providers = sorted((package / "vendor/kivy/core/window").glob("_window_sdl2*.pyd"))
        if len(providers) != 1:
            raise RuntimeError("Expected exactly one bundled Kivy SDL2 window provider")
        loaded.append(ctypes.WinDLL(str(providers[0].resolve())))
        print("Windows graphics DLLs and compiled SDL2 provider loaded successfully.", flush=True)
        if not interactive_window_station():
            print("No visible Windows desktop in this build session; interactive window test "
                  "must be performed on the installed app.", flush=True)
            return
        # This is a separate smoke-test process, not the production app.
        # Build supplies a private KIVY_HOME (no production user configuration).
        os.environ["KIVY_NO_ARGS"] = "1"
        from kivy.config import Config
        Config.set("graphics", "width", "320")
        Config.set("graphics", "height", "240")
        Config.set("graphics", "fullscreen", "0")
        from kivy.core.window import Window
        if Window is None:
            raise RuntimeError("Kivy could not initialize the Windows display provider")
        try:
            if Window.width <= 0 or Window.height <= 0:
                raise RuntimeError("Kivy created an invalid Windows display")
            print(f"Windows Kivy display verified: {Window.width}x{Window.height}", flush=True)
        finally:
            Window.close()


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
    parser.add_argument("--verify-graphics", action="store_true",
                        help="Verify bundled Windows graphics without accessing production data")
    args = parser.parse_args()
    if args.verify_graphics:
        # Always isolate smoke-test Kivy configuration, even when invoked locally.
        if args.prepare_only or args.import_from:
            parser.error("--verify-graphics cannot be used with data preparation or migration")
        with tempfile.TemporaryDirectory(prefix="m12-kivy-graphics-") as test_home:
            os.environ["KIVY_HOME"] = test_home
            os.environ["KIVY_NO_FILELOG"] = "1"
            os.environ["KIVY_NO_ARGS"] = "1"
            verify_graphics(PACKAGE)
        return
    import msvcrt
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
    with ExitStack() as stack:
        initialize_runtime(PACKAGE, stack, app)
        os.chdir(app)
        sys.argv = [str(app / "main.py")]
        runpy.run_path(sys.argv[0], run_name="__main__")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # A failed build probe must exit nonzero, not block on an invisible
        # MessageBox or write to the user's production directory.
        if "--verify-graphics" in sys.argv[1:]:
            raise
        logs = Path(os.environ["LOCALAPPDATA"]) / "M12 OS Production" / "Logs"
        logs.mkdir(parents=True, exist_ok=True)
        with (logs / "production-startup.log").open("a", encoding="utf-8") as f:
            traceback.print_exc(file=f)
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, "M12 OS could not start. See the local production startup log.", "M12 OS", 0x10)
        raise
