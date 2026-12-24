"""Run native builds over authenticated SSH, using a source-only ZIP.

Only a digest-checked source snapshot goes to the trusted build host, and
only its verified artifact and receipt return. No GitHub auth is forwarded.
"""
from __future__ import annotations
import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import zipfile

from release_snapshot import digest, require

# A single portable command, no shell metacharacters derived from the repository.
# Its stdout is reserved for the result ZIP; all diagnostics go to stderr.
REMOTE_PROGRAM = r'''
import hashlib, json, os, pathlib, re, shutil, sys, tempfile, zipfile
P = pathlib.Path
platform_name, expected, version = sys.argv[1:]
if platform_name == "macos":
    os.environ["PATH"] = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin:" + os.environ.get("PATH", "")
# Preserve binary stdout and redirect subprocess stdout too.
out = os.fdopen(os.dup(1), "wb")
os.dup2(2, 1)
def digest(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()
with tempfile.TemporaryDirectory(prefix="m12-native-") as temp:
    root = P(temp)
    incoming = root / "source.zip"
    with incoming.open("wb") as f:
        shutil.copyfileobj(sys.stdin.buffer, f)
    if digest(incoming) != expected:
        raise ValueError("Source snapshot transfer hash mismatch")
    snapshot = root / "source"
    snapshot.mkdir()
    with zipfile.ZipFile(incoming) as z:
        manifest = json.loads(z.read("release-input.json"))
        files = manifest["files"]
        if manifest["version"] != version or set(z.namelist()) != set(files) | {"release-input.json"} or len(z.namelist()) != len(files)+1:
            raise ValueError("Source snapshot manifest mismatch")
        for name, h in files.items():
            p = pathlib.PurePosixPath(name)
            if p.is_absolute() or str(p) != name or not p.parts or "\\" in name or ":" in name or any(x.startswith(".") for x in p.parts):
                raise ValueError("Unsafe snapshot path")
            target = snapshot / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(name) as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            if digest(target) != h:
                raise ValueError("Source snapshot file hash mismatch")
    sys.path.insert(0, str(snapshot / "tools"))
    if platform_name == "macos":
        import release_macos as builder
    elif platform_name == "windows":
        import release_windows as builder
    else:
        raise ValueError("Unknown platform")
    work = root / "build"
    work.mkdir()
    artifact, checksum = builder.build_snapshot(snapshot, files, version, work)
    receipt = {"platform": platform_name, "version": version, "source_sha256": expected,
               "artifact": artifact.name, "sha256": digest(artifact)}
    result = root / "result.zip"
    with zipfile.ZipFile(result, "w", compression=zipfile.ZIP_STORED) as z:
        z.write(artifact, artifact.name)
        z.writestr("receipt.json", json.dumps(receipt, sort_keys=True))
    with result.open("rb") as f:
        shutil.copyfileobj(f, out)
    out.flush()
out.close()
'''
# Windows OpenSSH 10.4 Preview can omit HKCU's Path from the SSH session.
# Restore it for this process only, not the machine or the user's registry.
WINDOWS_USER_ENV = r"""
import os, winreg
try:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as user_env:
        user_path, value_type = winreg.QueryValueEx(user_env, "Path")
except FileNotFoundError:
    user_path = ""
if not isinstance(user_path, str):
    raise RuntimeError("Unexpected Windows user Path registry value")
user_path = winreg.ExpandEnvironmentStrings(user_path)
entries = os.environ.get("PATH", "").split(";")
entries += user_path.split(";")
# Common user-only installations may exist before the interactive PATH refresh.
local = os.environ.get("LOCALAPPDATA")
home = os.environ.get("USERPROFILE")
if local:
    entries.append(os.path.join(local, "Microsoft", "WinGet", "Links"))
if home:
    entries.append(os.path.join(home, ".local", "bin"))
seen = set()
paths = []
for entry in entries:
    entry = entry.strip()
    if entry and entry.casefold() not in seen:
        seen.add(entry.casefold())
        paths.append(entry)
os.environ["PATH"] = ";".join(paths)
"""

# The initial py launcher itself may also be installed per-user. The fixed
# cmd.exe prefix adds the conventional Python.org directories only inside the
# SSH command. No powershell pipeline is used: ZIP stdin/stdout remain binary.
PYTHON = {"macos": "/opt/homebrew/bin/uv run --no-project --python 3.12 python",
          "windows": (r'set "PATH=%PATH%;%LOCALAPPDATA%\Programs\Python\Launcher;'
                      r'%LOCALAPPDATA%\Programs\Python\Python312" && py -3.12')}


def target_for(platform, override=None):
    target = override or os.environ.get("M12_" + platform.upper() + "_SSH") or {
        "macos": "m12-mac", "windows": "m12-windows"}[platform]
    require(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", target),
            "Invalid SSH host/alias")
    return target


def ssh_command(platform, host, source, *args):
    require(shutil.which("ssh"), "Install OpenSSH client on the coordinator")
    require(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", host), "Invalid SSH host")
    require(all(re.fullmatch(r"[A-Za-z0-9_.-]+", arg) for arg in args), "Invalid remote arguments")
    if platform == "windows":
        source = WINDOWS_USER_ENV + "\n" + source
    encoded = base64.b64encode(source.encode()).decode()
    remote = PYTHON[platform] + ' -c "exec(__import__(\'base64\').b64decode(\'' + encoded + '\'))"'
    if args:
        remote += " " + " ".join(args)
    return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes",
            "-o", "ForwardX11=no", "-o", "SendEnv=-*",
            "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=4", host, remote]


def preflight(platform, host):
    code = ("import sys,platform; assert sys.version_info[:2] >= (3,12); "
            + ("assert sys.platform == 'darwin' and platform.machine() == 'arm64'"
               if platform == "macos" else
               "assert sys.platform == 'win32' and platform.machine().lower() in ('amd64','x86_64')"))
    if platform == "windows":
        code += (
            "; import os, shutil; from pathlib import Path"
            "; assert shutil.which('uv'), 'Install uv in the Windows build account (not found after restoring user Path)'"
            "; assert shutil.which('ISCC.exe') or any("
            "(Path(os.environ[env]) / folder / 'ISCC.exe').is_file() "
            "for env in ('ProgramFiles(x86)', 'ProgramFiles', 'LOCALAPPDATA') "
            "if os.environ.get(env) for folder in ('Inno Setup 6', 'Programs/Inno Setup 6')), "
            "'Install Inno Setup 6 on the Windows build host'"
            "; print('Windows Python, uv and Inno Setup 6 are available')"
        )
    print(f"Checking native {platform} runner: {host}", flush=True)
    subprocess.run(ssh_command(platform, host, code), check=True, stdin=subprocess.DEVNULL)


def expected_artifact(platform, version):
    return {"macos": f"M12_OS-{version}-macos-arm64.dmg",
            "windows": f"M12_OS-{version}-windows-x64.exe"}[platform]


def receive_result(result, platform, version, source_hash, destination):
    name = expected_artifact(platform, version)
    with zipfile.ZipFile(result) as z:
        require(len(z.namelist()) == 2 and set(z.namelist()) == {name, "receipt.json"},
                "Unexpected native build result entries")
        receipt = json.loads(z.read("receipt.json"))
        require(receipt.get("artifact") == name and receipt.get("version") == version
                and receipt.get("platform") == platform and receipt.get("source_sha256") == source_hash
                and re.fullmatch(r"[a-f0-9]{64}", receipt.get("sha256", "")),
                "Native build receipt mismatch")
        artifact = destination / name
        with z.open(name) as src, artifact.open("xb") as dst:
            shutil.copyfileobj(src, dst)
        require(digest(artifact) == receipt["sha256"] and artifact.stat().st_size > 1024,
                "Native build artifact checksum mismatch")
    return artifact


def build_remote(platform, host, source, version, attempt):
    expected = digest(source)
    result = attempt / (platform + "-result.zip")
    print(f"Building {platform} on {host} from verified version {version}", flush=True)
    with source.open("rb") as src, result.open("xb") as out:
        subprocess.run(ssh_command(platform, host, REMOTE_PROGRAM, platform, expected, version),
                       check=True, stdin=src, stdout=out)
    return receive_result(result, platform, version, expected, attempt)
