#!/usr/bin/env python3
"""Build a per-user Windows x64 EXE installer from an approved source snapshot."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile

from release_macos import (EXACT, runtime_file, require, run, sha, requirement_lines,
                           check_tag, extract_reviewed_source, ReleaseError, dependency_roots)
from release_snapshot import copy_desktop_source

HERE = Path(__file__).resolve().parent
REQUIRED = EXACT | {"assets/icons/m12os.ico", "requirements.txt"}


def iscc_path():
    candidates = [shutil.which("ISCC.exe")]
    for env in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        if os.environ.get(env):
            base = Path(os.environ[env])
            candidates += [base / "Inno Setup 6/ISCC.exe",
                           base / "Programs/Inno Setup 6/ISCC.exe"]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    raise ReleaseError("Install Inno Setup 6 and make ISCC.exe available")


def require_tools():
    require(sys.platform == "win32" and platform.machine().lower() in {"amd64", "x86_64"},
            "Windows installer requires x64 Windows")
    require(shutil.which("uv"), "Install uv on the Windows builder")
    iscc_path()


def build_env():
    keep = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
            "USERPROFILE", "LOCALAPPDATA", "APPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
            "PROGRAMDATA", "HOMEDRIVE", "HOMEPATH", "OS", "PROCESSOR_ARCHITECTURE", "USERNAME"}
    return {k: v for k, v in os.environ.items() if k.upper() in keep}


def install_python(pkg, work, env):
    managed = work / "managed-python"
    uv_env = dict(env, UV_PYTHON_INSTALL_DIR=str(managed), UV_PYTHON_INSTALL_BIN="0")
    run(["uv", "--no-config", "python", "install", "--no-bin", "3.12"], cwd=work, env=uv_env)
    interpreter = Path(run(["uv", "--no-config", "python", "find", "--managed-python", "3.12"],
                           cwd=work, env=uv_env, capture=True)).resolve()
    base = Path(run([interpreter, "-I", "-c", "import sys;print(sys.base_prefix)"],
                    cwd=work, env=env, capture=True)).resolve()
    require(base.is_relative_to(managed.resolve()), "Python is outside the clean build")
    target = pkg / "Python"
    shutil.copytree(base, target, symlinks=True)
    require(not any(p.is_symlink() for p in target.rglob("*")), "Unexpected Python symlink")
    exe = target / interpreter.relative_to(base)
    require(exe.is_file() and exe.with_name("pythonw.exe").is_file(), "Windows Python launcher missing")
    return exe


def installer_text(ver, pkg, icon, output, exe):
    # All paths generated locally, not interpolated user input.
    require(all('"' not in str(p) and "\n" not in str(p) for p in (pkg, icon, output)), "Invalid installer path")
    rel = exe.with_name("pythonw.exe").relative_to(pkg)
    return rf'''[Setup]
AppId=com.m12os.m12os.production
AppName=M12 OS
AppVersion={ver}
AppVerName=M12 OS {ver}
DefaultDirName={{localappdata}}\M12 OS Production\Program
DefaultGroupName=M12 OS
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={{app}}\m12os.ico
SetupIconFile="{icon}"
OutputDir="{output}"
OutputBaseFilename=M12_OS-{ver}-windows-x64
Compression=lzma2
SolidCompression=yes
CloseApplications=yes
RestartApplications=no
[Files]
Source: "{pkg}\*"; DestDir: "{{app}}"; Flags: ignoreversion recursesubdirs createallsubdirs
[Icons]
Name: "{{group}}\M12 OS"; Filename: "{{app}}\{rel}"; Parameters: "-I -B ""{{app}}\bootstrap.py"""; WorkingDir: "{{app}}"; IconFilename: "{{app}}\m12os.ico"
Name: "{{userdesktop}}\M12 OS"; Filename: "{{app}}\{rel}"; Parameters: "-I -B ""{{app}}\bootstrap.py"""; WorkingDir: "{{app}}"; IconFilename: "{{app}}\m12os.ico"
'''
    

def verify_packaged_graphics(exe, pkg, work, smoke_env):
    try:
        subprocess.run([str(exe), "-I", "-B", str(pkg / "bootstrap.py"), "--verify-graphics"],
                       cwd=work, env=smoke_env, check=True, stdout=sys.stderr, timeout=120)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        raise ReleaseError("Windows packaged graphics smoke test failed: " + str(error)) from error


def build_windows(ver, work, populate):
    require_tools()
    env = build_env()
    pkg, build = work / "package", work / "build-inputs"
    pkg.mkdir()
    hashes = populate(pkg / "app", build)
    (pkg / "manifest.json").write_text(json.dumps({"version": ver, "files": hashes}, sort_keys=True))
    shutil.copy2(HERE / "windows_bootstrap.py", pkg / "bootstrap.py")
    shutil.copy2(build / "assets/icons/m12os.ico", pkg / "m12os.ico")
    exe = install_python(pkg, work, env)
    vendor = pkg / "vendor"
    req = work / "windows-requirements.txt"
    req.write_text("\n".join(dependency_roots(pkg / "app", build / "requirements.txt") +
                              ["kivy-deps.sdl2", "kivy-deps.angle", "kivy-deps.glew", "opencv-python"]) + "\n")
    run(["uv", "--no-config", "pip", "install", "--python", exe, "--target", vendor,
         "--only-binary", ":all:", "--index-url", "https://pypi.org/simple", "-r", req],
        cwd=work, env=env)
    for name in ("bin", "Scripts"):
        if (vendor / name).is_dir():
            shutil.rmtree(vendor / name)
    require(not any(p.is_symlink() for p in vendor.rglob("*")), "Unexpected dependency symlink")
    require(not any(vendor.glob("*.dist-info/direct_url.json")), "Unexpected direct URL metadata")
    code = ("import sys,platform; from pathlib import Path; v=Path(sys.argv[1]).resolve(); "
            "sys.path.insert(0,str(v)); import kivy,PIL,requests,openai,numpy,sounddevice,dateutil,websockets,cv2; "
            "assert platform.machine().lower() in ('amd64','x86_64'); "
            "assert all(Path(m.__file__).resolve().is_relative_to(v) for m in "
            "(kivy,PIL,requests,openai,numpy,sounddevice,dateutil,websockets,cv2))")
    smoke_env = dict(env, KIVY_HOME=str(work / "kivy-smoke"), KIVY_NO_ARGS="1")
    run([exe, "-I", "-B", "-c", code, vendor], cwd=work, env=smoke_env)
    # M12-013: import-only smoke tests missed the native graphics loader.
    # Run the actual packaged bootstrap's probe, isolated from personal state.
    # The SSH service may lack a visible desktop; even then require native DLL
    # and compiled SDL2 provider loading. Never wait indefinitely for a window.
    verify_packaged_graphics(exe, pkg, work, smoke_env)
    observed = {p.relative_to(pkg / "app").as_posix() for p in (pkg / "app").rglob("*") if p.is_file()}
    require(observed == set(hashes) and all(sha(pkg / "app" / p) == h for p, h in hashes.items()),
            "Unexpected or modified Windows application payload")
    script = work / "M12OS.iss"
    script.write_text(installer_text(ver, pkg, pkg / "m12os.ico", work, exe), encoding="utf-8-sig")
    run([iscc_path(), script], cwd=work, env=env)
    installer = work / f"M12_OS-{ver}-windows-x64.exe"
    require(installer.is_file() and installer.stat().st_size > 1024, "Windows installer missing")
    with installer.open("rb") as f:
        require(f.read(2) == b"MZ", "Windows installer is not a PE executable")
    checksum = work / "SHA256SUMS-windows-x64.txt"
    checksum.write_text(f"{sha(installer)}  {installer.name}\n")
    print("Windows installer built (unsigned; native installation test required):", installer)
    return installer, checksum


def build_snapshot(snapshot, files, ver, work):
    return build_windows(ver, work, lambda app, build: copy_desktop_source(
        snapshot, files, ver, app, build, REQUIRED, runtime_file))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    args = parser.parse_args()
    require_tools()
    repo = args.repo.expanduser().resolve()
    ver, tag, head = check_tag(repo)
    output = Path.home() / "Downloads" / ("M12_OS_Windows_v" + ver)
    output.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="windows-release-", dir=output))
    # Reuse committed-source extraction but with the Windows-only required set.
    import release_macos as mac
    mac.REQUIRED = REQUIRED
    installer, _ = build_windows(ver, work, lambda app, build: extract_reviewed_source(
        repo, head, ver, app, build))
    print("Local installer:", installer)


if __name__ == "__main__":
    try:
        main()
    except (ReleaseError, OSError, ValueError) as error:
        sys.exit("Windows release stopped: " + str(error))
