#!/usr/bin/env python3

from pathlib import Path
import sys


ANDROID_COMPONENTS = {
    "com.m12os.m12os.TimerAlarmReceiver": """
        <!-- M12 OS native Timer receiver -->
        <receiver
            android:name="com.m12os.m12os.TimerAlarmReceiver"
            android:enabled="true"
            android:exported="false" />

""",
    "com.m12os.m12os.EventAlarmReceiver": """
        <!-- M12 OS native Calendar Event receiver -->
        <receiver
            android:name="com.m12os.m12os.EventAlarmReceiver"
            android:enabled="true"
            android:exported="false" />

""",
    "com.m12os.m12os.ClockAlarmReceiver": """
        <!-- M12 OS native Clock Alarm receiver -->
        <receiver
            android:name="com.m12os.m12os.ClockAlarmReceiver"
            android:enabled="true"
            android:exported="false" />

""",
    "com.m12os.m12os.SpotifyControlReceiver": """
        <!-- M12 OS native Spotify control receiver -->
        <receiver
            android:name="com.m12os.m12os.SpotifyControlReceiver"
            android:enabled="true"
            android:exported="false" />

""",
    "com.m12os.m12os.VoiceForegroundService": """
        <!-- M12 OS foreground microphone service -->
        <service
            android:name="com.m12os.m12os.VoiceForegroundService"
            android:enabled="true"
            android:exported="false"
            android:foregroundServiceType="microphone" />

""",
}


def patch_manifest(path: Path) -> bool:
    if not path.exists():
        print(f"[SKIP] Not found: {path}")
        return False

    text = path.read_text(encoding="utf-8")

    missing = [
        name
        for name in ANDROID_COMPONENTS
        if name not in text
    ]

    if not missing:
        print(f"[OK] Already patched: {path}")
        return False

    marker = """        </activity>

"""

    if marker in text:
        insertion = marker
    else:
        application_marker = "</application>"

        if application_marker not in text:
            raise RuntimeError(
                f"Could not find Android component insertion point in {path}"
            )

        blocks = "".join(
            ANDROID_COMPONENTS[name]
            for name in missing
        )

        text = text.replace(
            application_marker,
            blocks + "    " + application_marker,
            1,
        )

        path.write_text(
            text,
            encoding="utf-8",
        )

        verify = path.read_text(
            encoding="utf-8"
        )

        still_missing = [
            name
            for name in ANDROID_COMPONENTS
            if name not in verify
        ]

        if still_missing:
            raise RuntimeError(
                f"Patch verification failed for {path}. "
                f"Missing: {still_missing}"
            )

        print(f"[PATCHED] {path}")
        return True

    blocks = "".join(
        ANDROID_COMPONENTS[name]
        for name in missing
    )

    text = text.replace(
        insertion,
        insertion + blocks,
        1,
    )

    path.write_text(
        text,
        encoding="utf-8",
    )

    verify = path.read_text(
        encoding="utf-8"
    )

    still_missing = [
        name
        for name in ANDROID_COMPONENTS
        if name not in verify
    ]

    if still_missing:
        raise RuntimeError(
            f"Patch verification failed for {path}. "
            f"Missing: {still_missing}"
        )

    print(f"[PATCHED] {path}")
    return True


def main() -> int:
    project_root = (
        Path(__file__)
        .resolve()
        .parent
        .parent
    )

    p4a_template = (
        project_root
        / ".buildozer"
        / "android"
        / "platform"
        / "python-for-android"
        / "pythonforandroid"
        / "bootstraps"
        / "_sdl_common"
        / "build"
        / "templates"
        / "AndroidManifest.tmpl.xml"
    )

    bootstrap_template = (
        project_root
        / ".buildozer"
        / "android"
        / "platform"
        / "build-arm64-v8a"
        / "build"
        / "bootstrap_builds"
        / "sdl2"
        / "templates"
        / "AndroidManifest.tmpl.xml"
    )

    print("M12 OS Android manifest patcher")
    print(f"Project root: {project_root}")
    print()

    changed = 0

    for target in (
        p4a_template,
        bootstrap_template,
    ):
        try:
            if patch_manifest(target):
                changed += 1
        except Exception as error:
            print(
                f"[ERROR] {target}: "
                f"{type(error).__name__}: {error}"
            )
            return 1

    print()

    if changed:
        print(
            f"Done. Patched {changed} "
            "manifest template(s)."
        )
    else:
        print(
            "Done. No changes were required."
        )

    print()
    print("Next command:")
    print("  buildozer android debug")

    return 0


if __name__ == "__main__":
    sys.exit(main())
