"""The M12 OS desktop identity; no preferences or credentials are changed."""
import os
import sys
from pathlib import Path

APP_ID = "com.m12os.m12os"
ICON_FILE = Path(__file__).resolve().parents[1] / "assets" / "icons" / "m12os.png"


def configure_desktop_identity():
    """Call before Kivy creates its SDL window."""
    if os.environ.get("ANDROID_ARGUMENT") or os.environ.get("ANDROID_PRIVATE"):
        return
    if sys.platform.startswith("linux"):
        # The desktop-entry filename and SDL window class share this identity.
        os.environ["SDL_VIDEO_X11_WMCLASS"] = APP_ID
        os.environ["SDL_VIDEO_WAYLAND_WMCLASS"] = APP_ID
        os.environ.setdefault("SDL_APP_NAME", "M12 OS")
    elif sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        except Exception:
            pass


def set_app_icon(app):
    """Set the supported Kivy App.icon property before App.run sets the window."""
    from kivy.utils import platform
    if platform in ("linux", "win", "macosx") and ICON_FILE.is_file():
        app.icon = str(ICON_FILE)
