"""Native Android packaging. The coordinator owns the version and publication."""
import shutil


def build_android(api, stage, attempt, ver, cfg, files, env, tools, generated):
    api.run(["buildozer", "android", "debug"], cwd=stage, env=env)
    candidates = list((stage / "bin").glob("*.apk"))
    api.require(len(candidates) == 1, "Expected exactly one newly built APK")
    apk = attempt / candidates[0].name
    shutil.copy2(candidates[0], apk)
    api.verify_apk(apk, ver, tools, files, env, cfg["app"]["android.minapi"], generated)
    return apk


if __name__ == "__main__":
    import subprocess
    import sys
    from pathlib import Path
    sys.exit(subprocess.call([sys.executable, str(Path(__file__).with_name("release.py")),
                              "--build-only", "--platforms", "android", *sys.argv[1:]]))
