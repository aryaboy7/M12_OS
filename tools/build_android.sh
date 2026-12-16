#!/bin/bash

set -e

export JAVA_HOME=/usr/lib/jvm/java-17-openjdk-amd64
export PATH="$JAVA_HOME/bin:$HOME/m12_android_tools:$PATH"

mkdir -p /tmp/m12-empty-pkgconfig
export PKG_CONFIG_PATH=/tmp/m12-empty-pkgconfig
export PKG_CONFIG_LIBDIR=/tmp/m12-empty-pkgconfig

PROJECT_ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$PROJECT_ROOT"

echo "========================================"
echo "M12 OS Android Build Environment"
echo "========================================"
echo "JAVA_HOME=$JAVA_HOME"
java -version
javac -version
echo "sdl2-config: $(which sdl2-config)"
echo "Python: $(which python)"
echo "========================================"

echo
echo "Patching Android manifest components..."
python tools/patch_android_manifest.py

P4A_MANIFEST_TEMPLATE="$PROJECT_ROOT/.buildozer/android/platform/python-for-android/pythonforandroid/bootstraps/_sdl_common/build/templates/AndroidManifest.tmpl.xml"

echo
echo "Verifying native Android components..."

for component in \
    TimerAlarmReceiver \
    EventAlarmReceiver \
    ClockAlarmReceiver \
    SpotifyControlReceiver \
    VoiceForegroundService
do
    if ! grep -q "com.m12os.m12os.$component" "$P4A_MANIFEST_TEMPLATE"; then
        echo "ERROR: $component is missing from Android manifest template."
        exit 1
    fi

    echo "OK: $component"
done

echo
echo "Verifying foreground-service permissions in buildozer.spec..."

for permission in \
    FOREGROUND_SERVICE \
    FOREGROUND_SERVICE_MICROPHONE \
    RECORD_AUDIO
do
    if ! grep -q "$permission" "$PROJECT_ROOT/buildozer.spec"; then
        echo "ERROR: $permission is missing from buildozer.spec."
        exit 1
    fi

    echo "OK: $permission"
done

echo
echo "Building M12 OS Android APK..."
buildozer android debug

GENERATED_MANIFEST="$PROJECT_ROOT/.buildozer/android/platform/build-arm64-v8a/dists/m12os/src/main/AndroidManifest.xml"

echo
echo "Verifying generated APK manifest..."

if [ ! -f "$GENERATED_MANIFEST" ]; then
    echo "ERROR: Generated AndroidManifest.xml was not found."
    exit 1
fi

for component in \
    TimerAlarmReceiver \
    EventAlarmReceiver \
    ClockAlarmReceiver \
    SpotifyControlReceiver \
    VoiceForegroundService
do
    if ! grep -q "com.m12os.m12os.$component" "$GENERATED_MANIFEST"; then
        echo "ERROR: $component is missing from generated AndroidManifest.xml."
        exit 1
    fi

    echo "OK: $component"
done

for permission in \
    android.permission.FOREGROUND_SERVICE \
    android.permission.FOREGROUND_SERVICE_MICROPHONE \
    android.permission.RECORD_AUDIO
do
    if ! grep -q "$permission" "$GENERATED_MANIFEST"; then
        echo "ERROR: $permission is missing from generated AndroidManifest.xml."
        exit 1
    fi

    echo "OK: $permission"
done

if ! grep -q 'android:foregroundServiceType="microphone"' "$GENERATED_MANIFEST"; then
    echo "ERROR: VoiceForegroundService is missing foregroundServiceType=microphone."
    exit 1
fi

echo "OK: VoiceForegroundService foregroundServiceType=microphone"

echo
echo "========================================"
echo "M12 OS Android build completed successfully"
echo "Native alarm/Spotify components are present"
echo "M12 Voice foreground service is present"
echo "========================================"
