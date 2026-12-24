"""Build the Zorin production .deb from the same isolated release snapshot."""
from __future__ import annotations

import ast
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


class ZorinReleaseError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise ZorinReleaseError(message)


def run(args, *, cwd=None, env=None, capture=False):
    proc = subprocess.run([str(a) for a in args], cwd=cwd, env=env, check=True,
                          text=True, stdout=subprocess.PIPE if capture else None)
    return proc.stdout.strip() if capture else None


def sha(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def check_zorin_host():
    require(sys.platform.startswith("linux"), "Zorin production packaging requires Linux")
    require(shutil.which("dpkg-deb") and shutil.which("dpkg"),
            "dpkg and dpkg-deb are required for the Zorin package")
    require(run(["dpkg", "--print-architecture"], capture=True) == "amd64",
            "This Zorin package targets amd64 (x86-64)")
    system = Path("/usr/bin/python3")
    require(system.is_file(), "Zorin system Python 3 is missing")
    minor = run([system, "-I", "-c",
                 "import sys;print(f'{sys.version_info.major}.{sys.version_info.minor}')"],
                capture=True)
    active_minor = f"{sys.version_info.major}.{sys.version_info.minor}"
    require(minor == active_minor,
            f"Use the working Zorin virtual environment with Python {minor}, not {active_minor}")
    require(re.fullmatch(r"3\.\d+", minor), "Unsupported system Python version")
    return minor


def imported_modules(stage, paths):
    """Find direct and literal dynamic imports in the approved application source."""
    found = set()
    for name in paths:
        if not name.endswith(".py"):
            continue
        tree = ast.parse((stage / name).read_bytes(), filename=name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.add(node.module.split(".")[0])
            elif isinstance(node, ast.Call) and node.args:
                fn, arg = node.func, node.args[0]
                if ((isinstance(fn, ast.Name) and fn.id in {"__import__", "import_module"})
                    or (isinstance(fn, ast.Attribute) and fn.attr == "import_module")):
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        found.add(arg.value.split(".")[0])
    return found


def dependency_inputs(stage, paths):
    """Resolve only application requirements/imports, pinned to current working venv."""
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    from packaging.version import Version
    from packaging.markers import default_environment

    installed = {}
    for dist in metadata.distributions():
        name = dist.metadata.get("Name")
        if name:
            key = canonicalize_name(name)
            # Only valid package/version metadata is used, never direct URLs or local paths.
            if re.fullmatch(r"[a-z0-9][a-z0-9-]*", key):
                version = str(Version(dist.version))
                require(key not in installed or installed[key] == version,
                        "Ambiguous installed Python package: " + key)
                installed[key] = version

    roots = {}
    for line in (stage / "requirements.txt").read_text().splitlines():
        raw = line.split(" #", 1)[0].strip()
        if not raw or raw.startswith("#"):
            continue
        try:
            req = Requirement(raw)
        except Exception as exc:
            raise ZorinReleaseError("Unsupported requirements.txt entry; use a named PyPI requirement") from exc
        require(req.url is None, "Direct URL dependencies are not included in production packages")
        if req.marker and not req.marker.evaluate(default_environment()):
            continue
        key = canonicalize_name(req.name)
        require(key in installed, "Install the application's dependency in the Zorin venv: " + key)
        require(not req.specifier or req.specifier.contains(installed[key], prereleases=True),
                "Working venv does not satisfy requirements.txt for " + key)
        roots.setdefault(key, set()).update(req.extras)

    # Include other third-party modules actually used by application sources,
    # if present in the working environment. Ignore app/stdlib modules.
    modules = imported_modules(stage, paths)
    modules |= {"pygame", "cv2", "ffpyplayer", "soundfile"}  # optional Kivy providers
    own = {Path(name).parts[0] for name in paths}
    mapping = metadata.packages_distributions()
    # Android JNI and platform-specific imports are not Linux dependencies.
    mobile_only = {"android", "jnius", "android_permissions", "objc", "AppKit", "Foundation",
                   "win32api", "win32con", "win32gui", "win32event", "win32com", "winsound"}
    for mod in sorted(modules - set(sys.stdlib_module_names) - own - mobile_only):
        for name in mapping.get(mod, ()):
            key = canonicalize_name(name)
            if key in installed:
                roots.setdefault(key, set())
    require("kivy" in roots and "openai" in roots, "Missing core desktop requirements")
    pins = []
    for name, extras in sorted(roots.items()):
        suffix = "[" + ",".join(sorted(extras)) + "]" if extras else ""
        pins.append(f"{name}{suffix}=={installed[name]}")
    constraints = [f"{name}=={version}" for name, version in sorted(installed.items())]
    return pins, constraints


def install_vendor(stage, paths, vendor, scratch, env):
    """Freshly install wheels, not a copy of a personal development venv."""
    pins, constraints = dependency_inputs(stage, paths)
    pins_file = scratch / "zorin-requirements.lock"
    constraints_file = scratch / "zorin-constraints.txt"
    pins_file.write_text("\n".join(pins) + "\n")
    constraints_file.write_text("\n".join(constraints) + "\n")
    vendor.mkdir(parents=True)
    # The release environment is already scrubbed of credentials. Ignore
    # pip user configuration and permit only ordinary named binary wheels.
    run([sys.executable, "-m", "pip", "--isolated", "install", "--disable-pip-version-check",
         "--no-input", "--no-compile", "--only-binary=:all:",
         "--index-url", "https://pypi.org/simple", "--target", vendor,
         "--requirement", pins_file, "--constraint", constraints_file],
        cwd=scratch, env=env)
    # Console entry points are unused and may contain build-machine shebangs.
    if (vendor / "bin").is_dir():
        shutil.rmtree(vendor / "bin")
    for item in vendor.rglob("*"):
        require(not item.is_symlink(), "Unexpected symbolic link in bundled Python dependencies")
    require(not any(vendor.glob("*.dist-info/direct_url.json")),
            "Unexpected direct-URL package metadata in production dependency bundle")
    # Verify critical native/runtime imports with the actual system interpreter,
    # not the development virtual environment or user site-packages.
    code = (
        "import sys; from pathlib import Path;"
        "v=Path(sys.argv[1]).resolve(); sys.path.insert(0,str(v));"
        "import kivy,PIL,requests,openai,numpy,sounddevice,dateutil,websockets;"
        "mods=(kivy,PIL,requests,openai,numpy,sounddevice,dateutil,websockets);"
        "assert all(Path(m.__file__).resolve().is_relative_to(v) for m in mods);"
        "print('Zorin bundled dependency imports passed')"
    )
    smoke_env = dict(env, KIVY_HOME=str(scratch / "kivy-smoke"),
                     KIVY_NO_ARGS="1", KIVY_NO_CONSOLELOG="1", PYTHONDONTWRITEBYTECODE="1")
    run(["/usr/bin/python3", "-I", "-B", "-c", code, vendor], cwd=scratch, env=smoke_env)


def write_control(root, ver, python_minor):
    major, minor = map(int, python_minor.split("."))
    # Linux system libraries are installed by apt. Python wheels ship inside
    # the package; the installed app never needs pip or the development venv.
    deps = (
        f"python3 (>= {major}.{minor}), python3 (<< {major}.{minor + 1}), "
        "ffmpeg, pulseaudio-utils, libportaudio2, libgl1, libegl1, "
        "libx11-6, libxext6, libxrender1, libxi6, libxrandr2, libxfixes3, "
        "libxcursor1, libxss1, libasound2t64 | libasound2, libpulse0"
    )
    control = root / "DEBIAN/control"
    control.parent.mkdir(parents=True)
    control.write_text(
        f"Package: m12os\nVersion: {ver}\nSection: utils\nPriority: optional\n"
        f"Architecture: amd64\nMaintainer: M12 OS\nDepends: {deps}\n"
        "Description: M12 OS desktop assistant (production)\n"
        " M12 OS with bundled Python dependencies and per-user application data.\n"
    )


def build_zorin_deb(stage, files, runtime_paths, launcher_source, ver, attempt, env, python_minor):
    """Package approved application files and verify the real .deb before returning."""
    require(re.fullmatch(r"\d+\.\d+\.\d+", ver), "Invalid Zorin package version")
    paths = sorted(runtime_paths)
    require({"main.py", "config/version.py", "assets/icons/m12os.png"} <= set(paths),
            "Missing Zorin production application source/icon")
    launcher_name = "tools/m12os_zorin_launcher.py"
    require(launcher_name in files and sha(launcher_source) == files[launcher_name],
            "Production launcher differs from reviewed source")
    work = Path(tempfile.mkdtemp(prefix="zorin-build-", dir=attempt))
    root = work / "deb-root"
    pkg = root / "usr/lib/m12os"
    app = pkg / "app"
    app.mkdir(parents=True)
    manifest = {}
    for name in paths:
        source = stage / name
        require(name in files and source.is_file() and not source.is_symlink()
                and sha(source) == files[name], "Zorin source mismatch: " + name)
        target = app / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        manifest[name] = files[name]
    (pkg / "manifest.json").write_text(json.dumps({"version": ver, "files": manifest},
                                                   sort_keys=True) + "\n")
    install_vendor(stage, paths, pkg / "vendor", work, env)
    launcher = root / "usr/bin/m12os"
    launcher.parent.mkdir(parents=True)
    shutil.copy2(launcher_source, launcher)
    launcher.chmod(0o755)
    icon = root / "usr/share/icons/hicolor/512x512/apps/m12os.png"
    icon.parent.mkdir(parents=True)
    shutil.copy2(app / "assets/icons/m12os.png", icon)
    desktop = root / "usr/share/applications/com.m12os.m12os.production.desktop"
    desktop.parent.mkdir(parents=True)
    desktop.write_text(
        "[Desktop Entry]\nType=Application\nName=M12 OS (Production)\n"
        "Comment=M12 OS personal assistant\nExec=/usr/bin/m12os\n"
        "Icon=m12os\nTerminal=false\nCategories=Utility;\n"
        "StartupWMClass=com.m12os.m12os\nStartupNotify=true\n"
    )
    write_control(root, ver, python_minor)
    # Files are system-owned and not writable by ordinary users. Runtime data
    # is created separately by the unprivileged launcher, never by dpkg.
    for path in root.rglob("*"):
        path.chmod(0o755 if path.is_dir() or path == launcher else (path.stat().st_mode & 0o755 | 0o444))
    output = attempt / f"m12os_{ver}_amd64.deb"
    run(["dpkg-deb", "--root-owner-group", "--build", root, output], env=env)

    for field, expected in (("Package", "m12os"), ("Version", ver), ("Architecture", "amd64")):
        require(run(["dpkg-deb", "--field", output, field], capture=True, env=env) == expected,
                "Incorrect .deb metadata: " + field)
    extracted = work / "verified-deb"
    run(["dpkg-deb", "--extract", output, extracted], env=env)
    installed = extracted / "usr/lib/m12os/app"
    observed = {p.relative_to(installed).as_posix() for p in installed.rglob("*") if p.is_file()}
    require(observed == set(manifest), "Unexpected or missing Zorin application payload")
    for name, expected in manifest.items():
        require(sha(installed / name) == expected, "Zorin package source hash mismatch: " + name)
    require(sha(extracted / "usr/bin/m12os") == files[launcher_name], "Zorin launcher hash mismatch")
    require(sha(extracted / "usr/share/icons/hicolor/512x512/apps/m12os.png")
            == files["assets/icons/m12os.png"], "Zorin launcher icon mismatch")
    require((extracted / "usr/lib/m12os/vendor").is_dir(), "Missing bundled Zorin dependencies")
    require((extracted / "usr/lib/m12os/manifest.json").read_bytes()
            == (pkg / "manifest.json").read_bytes(), "Zorin package manifest mismatch")
    require((extracted / "usr/share/applications/com.m12os.m12os.production.desktop").read_bytes()
            == desktop.read_bytes(), "Zorin desktop launcher mismatch")
    # Successful verification no longer needs two additional package trees.
    shutil.rmtree(extracted)
    shutil.rmtree(root)
    print(f"Zorin production package verified: {output.name}", flush=True)
    return output


if __name__ == "__main__":
    sys.exit(subprocess.call([sys.executable, str(Path(__file__).with_name("release.py")),
                              "--build-only", "--platforms", "linux", *sys.argv[1:]]))
