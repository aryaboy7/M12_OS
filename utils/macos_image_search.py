"""Fetch and display public Wikimedia search images using the app's trusted CA bundle.

The upload/camera attachment flow is deliberately not involved in this module.
Network and Pillow operations run off the Kivy UI thread.
"""
import io
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import weakref

import certifi

HOSTS = frozenset({"upload.wikimedia.org", "thumb.wikimedia.org"})
MAX_BYTES = 16 * 1024 * 1024
MAX_PIXELS = 40_000_000
MAX_EDGE = 2048
TIMEOUT = 12
MAX_DURATION = 20
USER_AGENT = "M12OS (Wikimedia image display; https://github.com/aryaboy7/M12_OS)"
_SLOTS = threading.BoundedSemaphore(8)


def normalize_image_url(url):
    """Only allow HTTPS Commons images; remove nonfunctional tracking parameters."""
    parts = urllib.parse.urlsplit(str(url))
    if (parts.scheme != "https" or parts.hostname not in HOSTS
            or parts.username is not None or parts.password is not None
            or parts.port not in (None, 443)
            or not parts.path.startswith("/wikipedia/commons/")):
        raise ValueError("Unsupported Wikimedia image URL")
    query = "&".join(
        segment for segment in parts.query.split("&")
        if segment and not urllib.parse.unquote_plus(segment.partition("=")[0]).lower().startswith("utm_")
    )
    return urllib.parse.urlunsplit(("https", parts.netloc, parts.path, query, ""))


class _CommonsRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Validate before following a redirect, not after contacting it.
        return super().redirect_request(req, fp, code, msg, headers, normalize_image_url(newurl))


def _fetch(url):
    url = normalize_image_url(url)
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where())),
        _CommonsRedirect(),
    )
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "image/*",
    })
    started = time.monotonic()
    with opener.open(request, timeout=TIMEOUT) as response:
        mime = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if not mime.startswith("image/"):
            raise ValueError("Server did not return an image")
        if int(response.headers.get("Content-Length") or 0) > MAX_BYTES:
            raise ValueError("Image is too large")
        chunks = []
        size = 0
        while True:
            if time.monotonic() - started > MAX_DURATION:
                raise TimeoutError("Image download timed out")
            chunk = response.read(min(65536, MAX_BYTES + 1 - size))
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_BYTES:
                raise ValueError("Image is too large")
            chunks.append(chunk)
    if not size:
        raise ValueError("Empty image")
    return b"".join(chunks)


def _decode_preview(payload):
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(payload)) as image:
        if image.width * image.height > MAX_PIXELS:
            raise ValueError("Image is too large to decode")
        image.load()
        prepared = ImageOps.exif_transpose(image)
        prepared.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
        prepared = prepared.convert("RGBA")
        out = io.BytesIO()
        prepared.save(out, format="PNG")
        return out.getvalue()


def fetch_preview(item):
    """Return a bounded, decoded PNG. Try the Commons original on a broken thumbnail."""
    thumb = normalize_image_url(item.get("image_url", ""))
    try:
        return _decode_preview(_fetch(thumb))
    except urllib.error.HTTPError as exc:
        if exc.code not in {403, 404, 410, 415, 422}:
            raise
        exc.close()
        original = normalize_image_url(item.get("original_url") or thumb)
        if original == thumb:
            raise
        return _decode_preview(_fetch(original))
    except (ValueError, OSError) as exc:
        # Don't retry a network/TLS/timeout problem or an oversized download.
        from PIL import UnidentifiedImageError
        if not isinstance(exc, UnidentifiedImageError):
            raise
        original = normalize_image_url(item.get("original_url") or thumb)
        if original == thumb:
            raise
        return _decode_preview(_fetch(original))


def _error_text(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, (TimeoutError, urllib.error.URLError)):
        return "network or certificate error"
    return type(exc).__name__


def create_mac_search_preview(item):
    """Return a Kivy widget with loading/error feedback and a main-thread texture."""
    from kivy.clock import Clock
    from kivy.core.image import Image as CoreImage
    from kivy.logger import Logger
    from kivy.uix.boxlayout import BoxLayout
    from kivy.uix.image import Image
    from kivy.uix.label import Label

    view = BoxLayout(orientation="vertical")
    image = Image(allow_stretch=True, keep_ratio=True)
    status = Label(text="Loading image…", halign="center", valign="middle")
    status.bind(size=lambda widget, size: setattr(widget, "text_size", size))
    view.add_widget(status)
    view._m12_image = image
    view._m12_status = status
    target = weakref.ref(view)

    def finish(payload, error, _dt):
        widget = target()
        if widget is None:
            return
        if error is None:
            try:
                # Give the loader a real verified format, independent of URL suffix.
                widget._m12_core = CoreImage(io.BytesIO(payload), ext="png", nocache=True)
                widget._m12_image.texture = widget._m12_core.texture
                widget.remove_widget(widget._m12_status)
                widget.add_widget(widget._m12_image)
                return
            except Exception as exc:
                error = _error_text(exc)
        widget._m12_status.text = "Unable to display image\n" + error
        Logger.warning("M12 Image Search: " + error)

    def worker():
        try:
            try:
                payload, error = fetch_preview(item), None
            except Exception as exc:
                payload, error = None, _error_text(exc)
            Clock.schedule_once(lambda dt: finish(payload, error, dt), 0)
        finally:
            _SLOTS.release()

    if _SLOTS.acquire(blocking=False):
        try:
            threading.Thread(target=worker, name="M12ImagePreview", daemon=True).start()
        except Exception:
            _SLOTS.release()
            status.text = "Unable to start image loader"
    else:
        status.text = "Image loader busy — try again"
    return view
