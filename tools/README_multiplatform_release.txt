M12 OS — coordinated production release tooling
=================================================

TOOLS
    release.py              coordinator, source selection, version, tests, GitHub
    release_linux.py        Zorin amd64 DEB builder
    release_android.py      Galaxy Fold-compatible arm64 APK builder
    release_macos.py        Apple Silicon DMG builder
    release_windows.py      Windows x64 per-user EXE installer builder
    remote_builder.py       authenticated SSH snapshot transport
    release_snapshot.py     reviewed source snapshot and file verification

CURRENT MAC RELEASE (0.5.17) — R2
The previous Mac build failed on an absolute dependency path inside the
uv-managed Python runtime. The corrected packager inspects Mach-O IDs, actual
loads and search paths, relocates references to verified bundled libraries,
and rejects unresolved external libraries. R2 also removes obsolete absolute wheel
RPATH commands (such as Pillow CI build paths) after checking that actual
@rpath dependencies remain resolvable. It hides the original build
runtime before the smoke test. Signing and DMG mount verification are retained.

On Mac, extract the ZIP in Downloads (leave the detached clean 0.5.17 worktree
unchanged). Run:
    cd ~/Documents/GitHub/M12_OS_Mac_Production
    python ~/Downloads/M12_OS_Multiplatform_Release_R2/tools/release_macos.py --repo "$PWD"

This retries the SAME published 0.5.17 tag / commit. It does not rebuild or
replace Linux or Android assets, and does not increment the version. It
builds a local DMG in Downloads/M12_OS_Mac_v0.5.17. Install and test it locally
before typing PUBLISH MAC 0.5.17. Mac app is ad-hoc signed, not notarized.
The Swift AVFoundation deprecation warnings are not the reported failure.

INSTALL ON ZORIN (main development repo)
    cd ~/Documents/GitHub/M12_OS
    python ~/Downloads/M12_OS_Multiplatform_Release_R2/install_release_architecture.py --repo "$PWD"
The installer checks the reviewed 0.5.17 release files before replacement,
saves originals in Downloads, and never changes the version or user data.
The installer also supports an exact upgrade from the previous multiplatform
release ZIP; install R2 in the Zorin development repo before the next release.
The old zorin_release.py is retained for compatibility; the new master uses
release_linux.py. The installer does not commit or push anything.

ONE-TIME BUILD HOST SETUP
The master runs on Zorin and retains your established Java 17, Android native
cache and Android signing certificate. Mac and Windows must be reachable via
authenticated SSH. The two native machines must be awake during the build.

Mac: Apple Silicon, working Xcode command line tools, Homebrew uv installed
at /opt/homebrew/bin/uv; enable Remote Login for your own account.
Windows: x64, OpenSSH Server, working 'py -3.12', uv on PATH for that account,
Inno Setup 6 (recent 6.x), with ISCC.exe on PATH or in its default install
directory. Windows creates an unsigned installer; test it before publication.

On Zorin create SSH host aliases in your existing ~/.ssh/config using your
actual machine addresses and accounts (example placeholders):
    Host m12-mac
        HostName MAC_LAN_ADDRESS
        User MAC_USERNAME

    Host m12-windows
        HostName WINDOWS_LAN_ADDRESS
        User WINDOWS_USERNAME

Set up normal SSH public-key authentication for those accounts, verify each
host key against the machine and restrict remote access to trusted hosts.
Do not disable host verification or share keys/tokens. Confirm these work:
    ssh m12-mac
    ssh m12-windows
Exit each connection. The master uses noninteractive BatchMode, strict host
key checking and no SSH agent forwarding. It checks both hosts before any
version increment. If you prefer other SSH aliases, set the environment vars
M12_MACOS_SSH and M12_WINDOWS_SSH, or supply --mac-host / --windows-host.
No GitHub login or Android keystore is sent to the native build hosts.

ONE COMMAND, AFTER SETUP
    python tools/release.py
Automatically selects the next version once, runs tests, builds a source-only
App Update ZIP and DEB/APK on Zorin, sends only the verified approved source
snapshot to the Mac and Windows engines, receives their verified artifacts,
and generates SHA256SUMS.txt. All four installers and the update zip must
exist. Only after explicit PUBLISH confirmation does the master commit
approved sources, push, create a draft, upload, download for byte verification
and publish the draft. A failed build never creates a release, and retry
keeps the same prepared version until successfully published. A failure after
creating a draft must be inspected on GitHub before retrying (no overwrite).

Optional single-platform testing, current version only, no publication:
    python tools/release_linux.py
    python tools/release_android.py
    python tools/release.py --build-only --platforms macos
    python tools/release.py --build-only --platforms windows

Standalone Mac builder: see 0.5.17 instructions above.
Standalone Windows builder: on clean existing release tag, after installing
uv, Python and Inno Setup, run:
    py -3.12 <extracted-folder>\tools\release_windows.py --repo <tag-worktree>
Windows produces an installer locally only. Installer stores program files
in LocalAppData\M12 OS Production\Program and data separately in UserData.
Source update restart uses bundled Python. Installation, camera, voice and
upgrade preservation still need actual Windows smoke tests.

SIGNING AND LIMITATIONS
The Android APK retains the existing debug signing identity. Mac is ad-hoc
signed, not Developer ID/notarized; Windows EXE is unsigned. The Linux and
Android checks are preserved. Headless tests in a Linux environment validate
source isolation, package structure, version selection, Mach-O relocation
logic and release coordination; they do not substitute for actual native
build, signing, or installation tests. Verify the Mac retry first. Enable and
test Windows next. Only then publish your first full coordinated release.
Never build the iPhone/iPad SwiftUI project using these Python scripts.
