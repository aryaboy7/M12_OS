M12 OS — one-command release workflow
======================================
Installed by the M12-006 Android APK updater patch.

From the activated M12 OS virtual environment:
  python tools/release.py

It reads config/version.py and buildozer.spec. Both must match. It compares
the current candidate against published stable GitHub releases and increments
the patch number automatically only after the current version is published.
A failed/cancelled attempt retains the same candidate on the next invocation.
If an existing draft/tag would conflict, publication stops without overwrite.
If local source is older than the published release, it refuses to release
until the source is brought up to date. For an explicit version override use:
  python tools/release.py --version X.Y.Z --notes "What changed"

No hardcoded release version. It will:
  1. Check the expected GitHub origin, current branch, auth and version.
  2. Automatically select the next version or reuse the unpublished candidate,
     and update both source version declarations.
  3. Select source files and run the full pytest suite in an isolated copy.
  4. Automatically select Java 17 and already-installed stable SDK tools.
     Apply android.skip_update=True in the temporary build only.
  5. Reuse the native dependency distribution that successfully built v0.5.5
     (python-for-android revision 7af1d132). A new upstream compile picked up
     incompatible desktop SDL2 headers. Link only the original native platform
     cache; keep the app source staging directory and APK isolated and fresh.
     Use a restricted environment to avoid leaking shell credentials.
  6. Make the cumulative code-only ZIP recognized by the existing App Update
     screen. No data directories, local config, backups, or credentials in it.
     The two built-in sounds are included in the APK only.
  7. Verify the APK package, versionName, versionCode, ABI, existing signing
     certificate and contents of private.tar against the approved source.
     Buildozer's generated sitecustomize.py is accepted only when its SHA-256
     exactly matches the installed Buildozer template; other unexpected
     payload files are still refused.
     Check the update ZIP and create SHA256SUMS.txt.
     If the native restart helper is present in source, also verify it is
     unexported, uses a separate process/task, and is compiled in Android DEX.
     Also verify REQUEST_INSTALL_PACKAGES, the distinct non-exported APK
     provider, its exact cache-only XML and installer/provider DEX classes.
  8. Ask for "PUBLISH X.Y.Z". Nothing is committed or pushed before this.
  9. Commit only selected code/version/test/release files, verify committed
     bytes, push the branch, and create a GitHub draft release.
 10. Download draft assets again and verify names, sizes and SHA-256 hashes.
     Publish as Latest only when these checks succeed.

Artifacts are retained under Downloads/M12_OS_vX.Y.Z/release-.../.
No personal-data deletion or automatic git reset, force push, merge, or
replacement of existing releases. A failed or cancelled build does not publish.
If a failure occurs after commit/push or draft creation, inspect GitHub before
retrying; the script refuses to overwrite existing releases/drafts. If --version
was specified, changed version declarations remain as a local candidate.

The APK is signed with the same existing Android debug certificate by design
to preserve upgrade compatibility. It is not a new production signing setup.
The GitHub ZIP is verified during publication. New Android App Updates use
the APK and checksums asset, check the installed signing certificate, and
request Android's installation confirmation. Desktop updates still use ZIP.
The first installation of the native APK installer uses the old source ZIP
followed by a one-time direct GitHub APK browser handoff, with a local backup.
Never uninstall or clear data.

The release verifier uses an explicit source and archive allowlist, including
only known built-in assets, not arbitrary local JSON/config files. It stops on
unexpected APK files or changed signing/SDK configuration. Review new built-in
assets or package formats before expanding the allowlist. It cannot detect every
possible secret embedded in code or remove any public historical Git data.

Do not delete the repository's existing .buildozer directory. The workflow
stops if the tested native dependency cache is missing or incompatible;
upgrading native dependencies requires a separately validated toolchain.

Preparation environment: 25 release workflow regression tests passed; actual Buildozer,
Android phone and GitHub publishing on your Zorin machine must still be tested.
