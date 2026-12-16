from pathlib import Path


ANDROID_COMPONENTS = {
    "com.m12os.m12os.M12UpdateFileProvider": """
        <!-- Verified APKs only; never expose personal data or backups. -->
        <provider
            android:name="com.m12os.m12os.M12UpdateFileProvider"
            android:authorities="${applicationId}.m12updates"
            android:exported="false"
            android:grantUriPermissions="true">
            <meta-data
                android:name="android.support.FILE_PROVIDER_PATHS"
                android:resource="@xml/m12_update_paths" />
        </provider>
""",
    "com.m12os.m12os.M12RestartActivity": """
        <!-- A visible, separate process relaunches the embedded interpreter. -->
        <activity
            android:name="com.m12os.m12os.M12RestartActivity"
            android:enabled="true"
            android:exported="false"
            android:process=":m12_restart"
            android:taskAffinity="${applicationId}.restart"
            android:excludeFromRecents="true"
            android:theme="@android:style/Theme.Material.NoActionBar" />
""",
    "com.m12os.m12os.M12PhotoFileProvider": """
        <!-- Share only temporary camera outputs, never app data -->
        <provider
            android:name="com.m12os.m12os.M12PhotoFileProvider"
            android:authorities="${applicationId}.m12photos"
            android:exported="false"
            android:grantUriPermissions="true">
            <meta-data
                android:name="android.support.FILE_PROVIDER_PATHS"
                android:resource="@xml/m12_photo_paths" />
        </provider>
""",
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

    # The hook also runs on reused distributions: ensure the resource
    # exists even when the manifest component was installed earlier.
    paths = manifest.parent / "res" / "xml" / "m12_photo_paths.xml"
    paths.parent.mkdir(parents=True, exist_ok=True)
    paths.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<paths><cache-path name="camera_outputs" path="m12_camera/" /></paths>\n',
        encoding="utf-8",
    )

    update_paths = paths.parent / "m12_update_paths.xml"
    update_paths.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<paths><cache-path name="verified_updates" path="m12_updates/" /></paths>\n',
        encoding="utf-8",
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
