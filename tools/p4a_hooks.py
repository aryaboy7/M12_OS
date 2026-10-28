from pathlib import Path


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


def before_apk_assemble(toolchain):
    dist_dir = Path(toolchain.ctx.dist_dir)

    manifest = (
        dist_dir
        / "m12os"
        / "src"
        / "main"
        / "AndroidManifest.xml"
    )

    if not manifest.exists():
        raise RuntimeError(
            f"M12 manifest hook: generated manifest not found: {manifest}"
        )

    text = manifest.read_text(encoding="utf-8")

    missing = [
        name
        for name in ANDROID_COMPONENTS
        if name not in text
    ]

    if not missing:
        print("[M12Hook] Native Android components already present.")
        return

    marker = "</application>"

    if marker not in text:
        raise RuntimeError(
            "M12 manifest hook: </application> not found"
        )

    blocks = "".join(
        ANDROID_COMPONENTS[name]
        for name in missing
    )

    text = text.replace(
        marker,
        blocks + "\n    " + marker,
        1,
    )

    manifest.write_text(
        text,
        encoding="utf-8",
    )

    verify = manifest.read_text(encoding="utf-8")

    still_missing = [
        name
        for name in ANDROID_COMPONENTS
        if name not in verify
    ]

    if still_missing:
        raise RuntimeError(
            "M12 manifest hook verification failed: "
            f"{still_missing}"
        )

    for name in missing:
        print(
            "[M12Hook] Added: "
            + name.rsplit(".", 1)[-1]
        )
