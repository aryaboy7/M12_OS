import hashlib
import json
import os
import re
import shutil
import ssl
import stat
import tempfile
import urllib.request
from urllib.parse import urlsplit
import certifi
import zipfile
from datetime import datetime
from pathlib import Path

SSL_CONTEXT = ssl.create_default_context(
    cafile=certifi.where()
)

from config.version import VERSION
from utils.logger import log
from utils import apk_update_backup


BASE_DIR = Path(__file__).resolve().parent.parent
UPDATES_DIR = BASE_DIR / "updates"
BACKUPS_DIR = BASE_DIR / "backups"

UPDATES_DIR.mkdir(exist_ok=True)
BACKUPS_DIR.mkdir(exist_ok=True)

GITHUB_OWNER = "aryaboy7"
GITHUB_REPO = "M12_OS"
LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"

MAX_APK_BYTES = 512 * 1024 * 1024
APK_CHECKSUM_ASSET = "SHA256SUMS.txt"
APK_HELPER_CLASS = "com.m12os.m12os.M12UpdateInstaller"


def android_update_mode():
    from kivy.utils import platform
    return platform == "android"


def expected_apk_name(version):
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Invalid release version")
    return f"m12os-{version}-arm64-v8a-debug.apk"


def approved_asset_url(url, tag, name):
    expected = f"/{GITHUB_OWNER}/{GITHUB_REPO}/releases/download/{tag}/{name}"
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc != "github.com" or
            parts.path != expected or parts.query or parts.fragment):
        raise ValueError("Update asset URL is not the expected M12 OS GitHub release")
    return url


def exact_release_asset(release, name):
    assets = [asset for asset in release.get("assets", []) if asset.get("name") == name]
    if len(assets) != 1:
        raise ValueError(f"Latest release must contain exactly one {name} asset")
    asset = assets[0]
    approved_asset_url(asset.get("browser_download_url", ""), release["tag_name"], name)
    return asset


def checksum_for_apk(raw, name):
    if len(raw) > 65536:
        raise ValueError("Update checksums file is too large")
    matches = []
    for line in raw.decode("ascii").splitlines():
        match = re.fullmatch(r"([0-9a-fA-F]{64})[ \t]+\*?(.+)", line)
        if match and match.group(2) == name:
            matches.append(match.group(1).lower())
    if len(matches) != 1:
        raise ValueError("Missing or duplicate APK checksum")
    return matches[0]


def android_asset_info(release, source_version, installed_version):
    tag = release.get("tag_name", "")
    if not re.fullmatch(r"M12_OS\d+\.\d+\.\d+", tag):
        raise ValueError("Invalid M12 OS release tag")
    remote = version_string_from_tag(tag)
    info = {"version": remote, "tag": tag,
            "release_name": release.get("name", tag),
            "notes": release.get("body", "") or release.get("name", ""),
            "local_version": source_version, "installed_apk": installed_version,
            "asset_kind": "apk", "file_url": "", "asset_name": "",
            "update_available": is_newer(remote, installed_version)
                and parse_version(remote) >= parse_version(source_version)}
    if not info["update_available"]:
        return info
    name = expected_apk_name(remote)
    asset = exact_release_asset(release, name)
    checksum = exact_release_asset(release, APK_CHECKSUM_ASSET)
    size = asset.get("size")
    if not isinstance(size, int) or not 0 < size <= MAX_APK_BYTES:
        raise ValueError("Invalid APK download size")
    info.update({"file_url": asset["browser_download_url"], "asset_name": name,
                 "checksum_url": checksum["browser_download_url"],
                 "apk_size": size, "api_digest": asset.get("digest")})
    return info


# Desktop ZIPs contain application sources. Never walk the whole installation
# for rollback: it also contains credentials, personal data and build caches.
DESKTOP_CODE_DIRS = (
    "screens", "services", "services/skills", "utils", "widgets", "plugins",
)


def _desktop_code(rel):
    return rel.as_posix() in {"main.py", "config/version.py"} or (
        rel.parent.as_posix() in DESKTOP_CODE_DIRS
        and not rel.name.startswith(".")
        and rel.suffix.lower() in {".py", ".kv"}
    )


def _has_link(root, rel):
    path = root
    for part in rel.parts:
        path = path / part
        if path.is_symlink():
            return True
    return False


def _rollback_files():
    for folder in (".", "config", *DESKTOP_CODE_DIRS):
        directory = BASE_DIR / folder
        if _has_link(BASE_DIR, Path(folder)) or not directory.is_dir():
            continue
        for path in directory.iterdir():
            rel = path.relative_to(BASE_DIR)
            if _desktop_code(rel) and not path.is_symlink() and path.is_file():
                yield rel


def parse_version(value):
    text = str(value)
    match = re.search(r"(\d+)[._](\d+)[._](\d+)", text)
    if not match:
        return (0, 0, 0)
    return tuple(int(x) for x in match.groups())


def version_string_from_tag(tag):
    version = parse_version(tag)
    return f"{version[0]}.{version[1]}.{version[2]}"


def is_newer(remote_version, local_version=VERSION):
    return parse_version(remote_version) > parse_version(local_version)


class Updater:
    def __init__(self, config=None, update_info_url=None):
        self.config = config
        self.update_info_url = update_info_url

    def check(self):
        try:
            request = urllib.request.Request(
                LATEST_RELEASE_API,
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "M12-OS-Updater"
                }
            )

            with urllib.request.urlopen(
                request,
                timeout=20,
                context=SSL_CONTEXT,
            ) as response:
                raw = response.read().decode("utf-8")
                release = json.loads(raw)

            tag_name = release.get("tag_name", "")
            release_name = release.get("name", tag_name)
            notes = release.get("body", "") or release_name
            remote_version = version_string_from_tag(tag_name)

            if android_update_mode():
                info = android_asset_info(release, VERSION, apk_update_backup.native_apk_version())
                if self.config:
                    self.config.set("last_update_check", datetime.now().isoformat(timespec="seconds"))
                return info

            asset_url = ""
            asset_name = ""

            for asset in release.get("assets", []):
                name = asset.get("name", "")
                url = asset.get("browser_download_url", "")

                if name.lower().endswith(".zip") and "m12_os" in name.lower():
                    asset_name = name
                    asset_url = url
                    break

            if not asset_url:
                return {
                    "error": "Latest GitHub release has no M12_OS ZIP asset.",
                    "local_version": VERSION,
                    "version": remote_version,
                    "notes": notes,
                    "file_url": "",
                    "update_available": False
                }

            info = {
                "version": remote_version,
                "tag": tag_name,
                "release_name": release_name,
                "notes": notes,
                "asset_name": asset_name,
                "asset_kind": "zip",
                "file_url": asset_url,
                "local_version": VERSION,
                "update_available": is_newer(remote_version, VERSION),
            }

            if self.config:
                self.config.set(
                    "last_update_check",
                    datetime.now().isoformat(timespec="seconds")
                )

            log.info(
                f"Updater check OK: local={VERSION}, "
                f"remote={remote_version}, asset={asset_name}"
            )

            return info

        except Exception as e:
            log.error(f"Updater check failed: {e}")
            return {
                "error": str(e),
                "local_version": VERSION,
                "update_available": False
            }

    def download(self, file_url):
        if not file_url:
            return {"ok": False, "error": "No download URL found."}

        try:
            filename = file_url.rstrip("/").split("/")[-1]
            if not filename.lower().endswith(".zip"):
                filename += ".zip"

            target = UPDATES_DIR / filename
            if target.exists():
                target.unlink()

            request = urllib.request.Request(
                file_url,
                headers={"User-Agent": "M12-OS-Updater"}
            )

            with urllib.request.urlopen(
                request,
                timeout=60,
                context=SSL_CONTEXT,
            ) as response:
                target.write_bytes(response.read())

            log.info(f"Update downloaded: {target}")
            return {"ok": True, "path": str(target)}

        except Exception as e:
            log.error(f"Updater download failed: {e}")
            return {"ok": False, "error": str(e)}

    @staticmethod
    def _validate_apk_info(info):
        if info.get("asset_kind") != "apk" or not info.get("update_available"):
            raise ValueError("No approved Android update selected")
        version = info["version"]
        tag = info["tag"]
        name = expected_apk_name(version)
        if tag != "M12_OS" + version or info.get("asset_name") != name:
            raise ValueError("Android release metadata mismatch")
        approved_asset_url(info["file_url"], tag, name)
        approved_asset_url(info["checksum_url"], tag, APK_CHECKSUM_ASSET)
        if not is_newer(version, apk_update_backup.native_apk_version()):
            raise ValueError("The installed APK is already current or newer")
        if not 0 < info["apk_size"] <= MAX_APK_BYTES:
            raise ValueError("Invalid APK download size")
        return name

    @staticmethod
    def has_native_apk_installer():
        try:
            from jnius import autoclass
            autoclass(APK_HELPER_CLASS)
            return True
        except Exception:
            return False

    def _apk_cache(self):
        root = Path(str(apk_update_backup.android_context().getCacheDir().getAbsolutePath()))
        cache = root / "m12_updates"
        if cache.is_symlink():
            raise ValueError("Invalid APK cache path")
        cache.mkdir(parents=True, exist_ok=True)
        return cache

    @staticmethod
    def _open_update_url(url, timeout=60):
        request = urllib.request.Request(url, headers={"User-Agent": "M12-OS-Updater"})
        response = urllib.request.urlopen(request, timeout=timeout, context=SSL_CONTEXT)
        if hasattr(response, "geturl") and urlsplit(response.geturl()).scheme != "https":
            response.close()
            raise ValueError("APK download redirected to an insecure URL")
        return response

    def download_apk(self, info, progress=None):
        """Stream and checksum the one approved arm64 APK in the private cache."""
        temporary = None
        try:
            name = self._validate_apk_info(info)
            with self._open_update_url(info["checksum_url"]) as response:
                expected = checksum_for_apk(response.read(65537), name)
            advertised = info.get("api_digest")
            if advertised and advertised.lower() != "sha256:" + expected:
                raise ValueError("GitHub APK digest disagrees with release checksums")
            cache = self._apk_cache()
            target = cache / name
            fd, temporary = tempfile.mkstemp(prefix=".apk-part-", dir=cache)
            total = 0
            digest = hashlib.sha256()
            last_percent = -1
            with os.fdopen(fd, "wb") as out, self._open_update_url(info["file_url"]) as response:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > info["apk_size"] or total > MAX_APK_BYTES:
                        raise ValueError("Unexpected APK download size")
                    digest.update(chunk)
                    out.write(chunk)
                    percent = total * 100 // info["apk_size"]
                    if progress and percent != last_percent:
                        progress(percent)
                        last_percent = percent
                out.flush()
                os.fsync(out.fileno())
            if total != info["apk_size"] or digest.hexdigest() != expected:
                raise ValueError("APK download failed size or SHA-256 verification")
            os.replace(temporary, target)
            temporary = None
            return {"ok": True, "path": str(target), "sha256": expected, "version": info["version"]}
        except Exception as error:
            log.error(f"APK update download failed: {error}")
            return {"ok": False, "error": str(error)}
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)

    def prepare_apk_install(self, info, downloaded):
        """Verify package and signer, then snapshot user data before any install."""
        try:
            name = self._validate_apk_info(info)
            if downloaded.get("version") != info["version"]:
                raise ValueError("Downloaded version is no longer selected")
            path = Path(downloaded["path"])
            expected = downloaded["sha256"]
            if path.is_symlink() or path.resolve() != (self._apk_cache() / name).resolve():
                raise ValueError("Downloaded APK is outside approved cache")
            from jnius import autoclass
            helper = autoclass(APK_HELPER_CLASS)
            helper.verify(apk_update_backup.android_context(), str(path), info["version"], expected)
            apk_update_backup.prepare_snapshot(BASE_DIR, apk_update_backup.files_root(), info["version"])
            return {"ok": True}
        except Exception as error:
            log.error(f"APK install preparation failed: {error}")
            return {"ok": False, "error": str(error)}

    def prepare_apk_bootstrap(self, info):
        """Legacy APKs lack the install permission/helper. Keep data safe first."""
        try:
            self._validate_apk_info(info)
            apk_update_backup.prepare_snapshot(BASE_DIR, apk_update_backup.files_root(), info["version"])
            return {"ok": True}
        except Exception as error:
            log.error(f"APK bootstrap preparation failed: {error}")
            return {"ok": False, "error": str(error)}

    def launch_apk_install(self, info, downloaded, on_result, bootstrap=False):
        """Open only an explicit Android installation action on the UI thread."""
        from kivy.clock import Clock

        def report(result):
            Clock.schedule_once(lambda dt: on_result(result), 0)

        try:
            from android.runnable import run_on_ui_thread
            from jnius import autoclass

            @run_on_ui_thread
            def launch():
                try:
                    self._validate_apk_info(info)
                    activity = apk_update_backup.android_context()
                    if bootstrap:
                        # The current installed APK cannot grant/install APKs.
                        # Open the exact official HTTPS asset, not a GitHub page.
                        Intent = autoclass("android.content.Intent")
                        Uri = autoclass("android.net.Uri")
                        activity.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(info["file_url"])))
                        report({"ok": True, "stage": "bootstrap"})
                    else:
                        helper = autoclass(APK_HELPER_CLASS)
                        stage = str(helper.launchInstaller(activity, downloaded["path"],
                                                           info["version"], downloaded["sha256"]))
                        report({"ok": True, "stage": stage})
                except Exception as error:
                    report({"ok": False, "error": str(error)})
            launch()
        except Exception as error:
            report({"ok": False, "error": str(error)})

    def latest_downloaded_zip(self):
        zips = sorted(
            UPDATES_DIR.glob("*.zip"),
            key=lambda p: p.stat().st_mtime,
            reverse=True
        )
        return zips[0] if zips else None

    def make_backup(self):
        if BACKUPS_DIR.is_symlink():
            raise RuntimeError("The desktop backups folder cannot be a symbolic link.")
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        # Create an owner-only file exclusively, even for two updates in one second.
        archive = tempfile.NamedTemporaryFile(
            dir=BACKUPS_DIR, prefix=f"M12_OS_backup_{VERSION}_{stamp}_",
            suffix=".zip", delete=False,
        )
        backup_path = Path(archive.name)
        try:
            with archive, zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
                for rel in _rollback_files():
                    zf.write(BASE_DIR / rel, rel)
        except Exception:
            backup_path.unlink(missing_ok=True)
            raise

        log.info(f"Backup created: {backup_path}")
        return backup_path

    def _find_update_root(self, extracted_dir):
        extracted_dir = Path(extracted_dir)

        possible_roots = [
            extracted_dir / "M12_OS",
            extracted_dir / "M12_OS-main",
            extracted_dir / "M12_05",
            extracted_dir / "M12_05-main",
        ]

        for root in possible_roots:
            if (root / "main.py").exists():
                return root

        candidates = list(extracted_dir.rglob("main.py"))

        for main_file in candidates:
            parent = main_file.parent
            if (
                (parent / "screens").exists()
                and
                (parent / "config").exists()
                and
                (parent / "utils").exists()
            ):
                return parent

        if candidates:
            return candidates[0].parent

        raise RuntimeError("Update ZIP does not contain main.py")

    def install_zip(self, zip_path=None):
        if android_update_mode():
            return {"ok": False, "error": "Android updates must use the verified APK."}
        try:
            source_zip = Path(zip_path) if zip_path else self.latest_downloaded_zip()

            if not source_zip or not source_zip.exists():
                return {"ok": False, "error": "No downloaded ZIP found."}

            backup_path = self.make_backup()

            with tempfile.TemporaryDirectory(prefix="m12_update_") as tmp:
                tmp_path = Path(tmp)

                with zipfile.ZipFile(source_zip, "r") as zf:
                    # zipfile would otherwise materialize link targets as text.
                    zf.extractall(tmp_path, members=(
                        entry for entry in zf.infolist()
                        if not stat.S_ISLNK(entry.external_attr >> 16)
                    ))

                update_root = self._find_update_root(tmp_path)

                copied = 0
                skipped = 0

                for src in update_root.rglob("*"):
                    if not src.is_file():
                        continue

                    rel_path = src.relative_to(update_root)

                    if not _desktop_code(rel_path) or _has_link(BASE_DIR, rel_path):
                        skipped += 1
                        continue

                    dst = BASE_DIR / rel_path

                    try:
                        dst.parent.mkdir(parents=True, exist_ok=True)

                        if dst.exists():
                            try:
                                dst.unlink()
                            except Exception:
                                pass

                        shutil.copy2(src, dst)
                        copied += 1

                    except PermissionError as e:
                        skipped += 1
                        log.error(f"Permission denied copying {rel_path}: {e}")
                        continue

            log.info(
                f"Update installed: {source_zip} files={copied} skipped={skipped}"
            )

            return {
                "ok": True,
                "zip": str(source_zip),
                "backup": str(backup_path),
                "files_copied": copied,
                "files_skipped": skipped,
                "message": "Update installed. Fully close and reopen M12 OS."
            }

        except Exception as e:
            log.error(f"Install failed: {e}")
            return {"ok": False, "error": str(e)}

    def restart_app(self, on_result=None):
        """Restart the app using its native Android activity, or exec on desktop.

        Report recoverable errors to the updater instead of terminating Android
        when a source-only update has not installed the native helper yet.
        """
        from kivy.utils import platform

        def report(ok, message):
            if on_result is not None:
                from kivy.clock import Clock
                Clock.schedule_once(lambda dt: on_result(ok, message), 0)

        if platform == "android":
            try:
                from android.runnable import run_on_ui_thread
                from jnius import autoclass

                @run_on_ui_thread
                def restart_android():
                    try:
                        activity = autoclass("org.kivy.android.PythonActivity").mActivity
                        if activity is None:
                            raise RuntimeError("Android activity unavailable")
                        helper = autoclass("com.m12os.m12os.M12RestartActivity")
                        helper.requestRestart(activity)
                        log.info("Android M12 restart helper launched")
                        report(True, "Restarting M12 OS…")
                    except Exception as error:
                        log.error(f"Android restart unavailable: {error}")
                        report(False,
                            "Automatic restart is unavailable in this installed APK. "
                            "Install the updated M12 OS APK over your existing app, "
                            "or close M12 OS and reopen it manually. Do not clear app data.")

                restart_android()
            except Exception as error:
                log.error(f"Android restart scheduling failed: {error}")
                report(False, "Could not start Android restart. Close M12 OS and reopen it manually.")
            return

        try:
            python = os.sys.executable
            args = [python] + os.sys.argv
            log.info("Restarting M12 OS")
            os.execv(python, args)
        except Exception as error:
            log.error(f"Desktop restart failed: {error}")
            report(False, "Could not restart M12 OS. Close and reopen it manually.")
