"""Private, temporary photo attachments. No network requests in this module."""
import base64
import io
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

MAX_DIMENSION = 1600
MAX_PIXELS = 60_000_000
MAX_INPUT_BYTES = 80 * 1024 * 1024
MAX_JPEG_BYTES = 5 * 1024 * 1024
JPEG_PREFIX = "data:image/jpeg;base64,"


class PhotoAttachment:
    """Owns only a normalized temporary JPEG, never the selected original."""

    def __init__(self, path, *, preview_only=False):
        self.path = Path(path)
        self.preview_only = bool(preview_only)

    def data_url(self):
        with self.path.open("rb") as file:
            data = file.read(MAX_JPEG_BYTES + 1)
        if not data.startswith(b"\xff\xd8\xff") or len(data) > MAX_JPEG_BYTES:
            raise ValueError("Photo could not be prepared as a supported JPEG.")
        return JPEG_PREFIX + base64.b64encode(data).decode("ascii")

    def remove(self):
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass


def _new_file(directory=None):
    if directory is not None:
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="m12_photo_", suffix=".jpg", dir=directory)
    os.close(fd)
    return Path(name)


def _check_dimensions(width, height):
    if min(width, height) < 1 or width * height > MAX_PIXELS:
        raise ValueError("Photo is too large or not a supported image.")


def _validate_output(path, preview_only=False):
    attachment = PhotoAttachment(path, preview_only=preview_only)
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            magic = f.read(3)
        if not 3 < size <= MAX_JPEG_BYTES or magic != b"\xff\xd8\xff":
            raise ValueError("Photo could not be converted to a supported JPEG.")
    except Exception:
        attachment.remove()
        raise
    return attachment


def prepare_desktop_image(source, directory=None):
    """Decode with Pillow (already a desktop requirement), scale and strip EXIF."""
    from PIL import Image, ImageOps

    source = Path(source)
    if not source.is_file() or source.stat().st_size > MAX_INPUT_BYTES:
        raise ValueError("Select an image smaller than 80 MB.")
    path = _new_file(directory)
    try:
        with Image.open(source) as original:
            _check_dimensions(*original.size)
            if getattr(original, "is_animated", False):
                original.seek(0)
            # JPEG draft reduces decode memory on large phone photos.
            if original.format == "JPEG":
                original.draft("RGB", (MAX_DIMENSION, MAX_DIMENSION))
            image = ImageOps.exif_transpose(original)
            image.thumbnail((MAX_DIMENSION, MAX_DIMENSION), Image.Resampling.LANCZOS)
            rgba = image.convert("RGBA")
            rgb = Image.new("RGB", rgba.size, "white")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
            rgb.save(path, format="JPEG", quality=85, optimize=True)
        return _validate_output(path)
    except Exception:
        path.unlink(missing_ok=True)
        raise



GALLERY_IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif",
                                      ".tif", ".tiff"})


def desktop_gallery_entries(directory):
    """Return folders first, then supported image files (case insensitive)."""
    directory = Path(directory).expanduser().resolve()
    entries = []
    for item in directory.iterdir():
        if item.name.startswith("."):
            continue
        try:
            if item.is_dir():
                entries.append((item, True))
            elif item.is_file() and item.suffix.lower() in GALLERY_IMAGE_EXTENSIONS:
                entries.append((item, False))
        except OSError:
            continue
    entries.sort(key=lambda entry: (not entry[1], entry[0].name.casefold(), entry[0].name))
    return entries


def prepare_gallery_thumbnail(source, size=(256, 192)):
    """Return a small private in-memory JPEG; never modify or copy the original."""
    from PIL import Image, ImageOps
    source = Path(source)
    if (not source.is_file() or source.suffix.lower() not in GALLERY_IMAGE_EXTENSIONS
            or source.stat().st_size > MAX_INPUT_BYTES):
        raise ValueError("Unsupported picture.")
    with Image.open(source) as original:
        _check_dimensions(*original.size)
        if original.format == "JPEG":
            original.draft("RGB", size)
        if getattr(original, "is_animated", False):
            original.seek(0)
        image = ImageOps.exif_transpose(original)
        image.thumbnail(size, Image.Resampling.LANCZOS)
        rgba = image.convert("RGBA")
        rgb = Image.new("RGB", rgba.size, "white")
        rgb.paste(rgba, mask=rgba.getchannel("A"))
        output = io.BytesIO()
        rgb.save(output, format="JPEG", quality=80)
        return output.getvalue()


def linux_camera_devices():
    """List local V4L2 device nodes without opening or recording a camera."""
    devices = [p for p in Path("/dev").glob("video*")
               if re.fullmatch(r"video\d+", p.name) and p.is_char_device()]
    return sorted(devices, key=lambda p: int(p.name[5:]))


def capture_linux_camera_photo(device, cancelled, *, directory=None, timeout=12):
    """Capture one still on explicit request. No audio, networking or originals.

    FFmpeg's V4L2 capture is independent of the Kivy webcam provider. Keep
    the frame private, normalize it through the existing desktop image path,
    and always stop capture and remove the raw temporary frame.
    """
    device = Path(device)
    if device not in linux_camera_devices():
        raise ValueError("The selected webcam is no longer connected.")
    if not os.access(device, os.R_OK | os.W_OK):
        raise PermissionError("Webcam access denied. Check Zorin camera permissions.")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("Install FFmpeg on Zorin to use the still camera.")
    if cancelled.is_set():
        return None
    raw = _new_file(directory)
    process = None
    photo = None
    try:
        # Use the camera's supported default format/resolution, rather than
        # forcing 1280x720 on a webcam that cannot supply that mode.
        process = subprocess.Popen(
            [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
             "-f", "video4linux2", "-i", str(device), "-frames:v", "1",
             "-an", "-c:v", "mjpeg", "-q:v", "3", "-y", str(raw)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + timeout
        while process.poll() is None:
            if cancelled.wait(0.1):
                return None
            if time.monotonic() >= deadline:
                raise TimeoutError("Webcam did not return a picture. Check whether it is busy.")
        if cancelled.is_set():
            return None
        if process.returncode != 0 or raw.stat().st_size == 0:
            raise RuntimeError("Webcam could not capture a frame. Try another device or close other camera apps.")
        photo = prepare_desktop_image(raw, directory=directory)
        if cancelled.is_set():
            photo.remove()
            return None
        return photo
    finally:
        try:
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
        finally:
            raw.unlink(missing_ok=True)



class _JpegFrameBuffer:
    """Split a bounded FFmpeg image2pipe stream into complete JPEG frames."""
    def __init__(self):
        self.buffer = bytearray()

    def feed(self, chunk):
        self.buffer.extend(chunk)
        frames = []
        while self.buffer:
            start = self.buffer.find(b"\xff\xd8")
            if start < 0:
                self.buffer[:] = self.buffer[-1:] if self.buffer[-1:] == b"\xff" else b""
                break
            if start:
                del self.buffer[:start]
            end = self.buffer.find(b"\xff\xd9", 2)
            if end < 0:
                if len(self.buffer) > MAX_JPEG_BYTES:
                    self.buffer.clear()
                    raise RuntimeError("Webcam produced an oversized preview frame.")
                break
            end += 2
            if end > MAX_JPEG_BYTES:
                raise RuntimeError("Webcam produced an oversized preview frame.")
            frames.append(bytes(self.buffer[:end]))
            del self.buffer[:end]
        return frames


class LinuxCameraPreview:
    """Local live preview. One latest JPEG in RAM, no audio or recording."""
    def __init__(self, device, cancelled, timeout=12):
        self.device = Path(device)
        self.cancelled = cancelled
        self.timeout = timeout
        self._stop = threading.Event()
        self.finished = threading.Event()
        self._lock = threading.Lock()
        self._sequence = 0
        self._latest = None
        self.error = None

    def stop(self):
        self._stop.set()

    def _stopping(self):
        return self._stop.is_set() or self.cancelled.is_set()

    def latest_frame(self):
        with self._lock:
            return self._sequence, self._latest

    def _command(self, ffmpeg):
        return [
            ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "video4linux2", "-i", str(self.device),
            "-an", "-sn", "-dn",
            "-vf", "fps=10,scale=1280:960:force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-c:v", "mjpeg", "-q:v", "3", "-threads", "1",
            "-f", "image2pipe", "pipe:1",
        ]

    def run(self):
        import select
        process = None
        try:
            if self._stopping():
                return
            if self.device not in linux_camera_devices():
                raise RuntimeError("The selected webcam is no longer connected.")
            if not os.access(self.device, os.R_OK | os.W_OK):
                raise PermissionError("Webcam access denied. Check camera permissions.")
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise RuntimeError("FFmpeg is required. On Zorin: sudo apt install ffmpeg")
            process = subprocess.Popen(
                self._command(ffmpeg), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            parser = _JpegFrameBuffer()
            fd = process.stdout.fileno()
            deadline = time.monotonic() + self.timeout
            while not self._stopping():
                if time.monotonic() >= deadline:
                    raise TimeoutError("No live webcam frames. Check that another app is not using the camera.")
                if not select.select([fd], [], [], 0.1)[0]:
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    if not self._stopping():
                        raise RuntimeError("Live camera preview ended. Try another webcam or the still camera.")
                    break
                for frame in parser.feed(chunk):
                    with self._lock:
                        self._sequence += 1
                        self._latest = frame
                    deadline = time.monotonic() + self.timeout
        except (PermissionError, RuntimeError, TimeoutError) as exc:
            if not self._stopping():
                self.error = str(exc)
        except Exception:
            if not self._stopping():
                self.error = "Unable to open the live webcam preview."
        finally:
            try:
                if process is not None:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=2)
                    if process.stdout is not None:
                        process.stdout.close()
            finally:
                with self._lock:
                    self._latest = None
                self.finished.set()


def prepare_linux_camera_frame(frame, directory=None):
    """Attach exactly the displayed preview frame using private JPEG storage."""
    if not isinstance(frame, bytes) or not frame.startswith(b"\xff\xd8") or not frame.endswith(b"\xff\xd9"):
        raise ValueError("No valid webcam picture is available.")
    if len(frame) > MAX_JPEG_BYTES:
        raise ValueError("Webcam picture is too large.")
    raw = _new_file(directory)
    try:
        raw.write_bytes(frame)
        return prepare_desktop_image(raw, directory=directory)
    finally:
        raw.unlink(missing_ok=True)


def _android_cache(activity, folder):
    path = Path(str(activity.getCacheDir().getAbsolutePath())) / folder
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_android_bitmap(activity, bitmap, orientation=1, preview_only=False):
    """Use Android's native decoder/encoder; no new Pillow dependency on Android."""
    from jnius import autoclass
    Bitmap = autoclass("android.graphics.Bitmap")
    Matrix = autoclass("android.graphics.Matrix")
    Format = autoclass("android.graphics.Bitmap$CompressFormat")
    FileOutputStream = autoclass("java.io.FileOutputStream")
    path = _new_file(_android_cache(activity, "m12_image_attachments"))
    transformed = bitmap
    scaled = bitmap
    try:
        if bitmap is None:
            raise ValueError("Android could not decode the selected picture.")
        width, height = int(bitmap.getWidth()), int(bitmap.getHeight())
        _check_dimensions(width, height)
        ratio = min(1.0, MAX_DIMENSION / max(width, height))
        if ratio < 1:
            scaled = Bitmap.createScaledBitmap(bitmap, max(1, round(width * ratio)),
                                               max(1, round(height * ratio)), True)
        matrix = Matrix()
        # EXIF orientation 2–8, including mirrored camera images.
        if orientation == 2:
            matrix.setScale(-1.0, 1.0)
        elif orientation == 3:
            matrix.setRotate(180.0)
        elif orientation == 4:
            matrix.setScale(1.0, -1.0)
        elif orientation == 5:
            matrix.setRotate(90.0)
            matrix.postScale(-1.0, 1.0)
        elif orientation == 6:
            matrix.setRotate(90.0)
        elif orientation == 7:
            matrix.setRotate(-90.0)
            matrix.postScale(-1.0, 1.0)
        elif orientation == 8:
            matrix.setRotate(-90.0)
        transformed = scaled
        if orientation in range(2, 9):
            transformed = Bitmap.createBitmap(scaled, 0, 0, scaled.getWidth(),
                                              scaled.getHeight(), matrix, True)
        stream = FileOutputStream(str(path))
        try:
            if not transformed.compress(Format.JPEG, 85, stream):
                raise ValueError("Could not encode the picture.")
        finally:
            stream.close()
        return _validate_output(path, preview_only)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    finally:
        # The temporary bitmap is not retained after encoding.
        for candidate in (transformed, scaled, bitmap):
            if candidate is not None:
                try:
                    if not candidate.isRecycled():
                        candidate.recycle()
                except Exception:
                    pass


def prepare_android_uri(activity, uri):
    """Read only the chosen content URI. Decode with a bounded sample size."""
    from jnius import autoclass
    Factory = autoclass("android.graphics.BitmapFactory")
    Options = autoclass("android.graphics.BitmapFactory$Options")
    resolver = activity.getContentResolver()

    def with_stream(function):
        stream = resolver.openInputStream(uri)
        if stream is None:
            raise ValueError("No picture was returned by the picker.")
        try:
            return function(stream)
        finally:
            stream.close()

    bounds = Options()
    bounds.inJustDecodeBounds = True
    with_stream(lambda stream: Factory.decodeStream(stream, None, bounds))
    width, height = int(bounds.outWidth), int(bounds.outHeight)
    _check_dimensions(width, height)
    orientation = 1
    # Android's ExifInterface is available for the app's min API 24.
    try:
        Exif = autoclass("android.media.ExifInterface")
        orientation = int(with_stream(lambda stream:
            Exif(stream).getAttributeInt(Exif.TAG_ORIENTATION, 1)))
    except Exception:
        pass

    options = Options()
    sample = 1
    while max(width, height) // sample > MAX_DIMENSION * 2:
        sample *= 2
    options.inSampleSize = sample
    bitmap = with_stream(lambda stream: Factory.decodeStream(stream, None, options))
    return _write_android_bitmap(activity, bitmap, orientation)


class AndroidPhotoPicker:
    """Launch the native picker/camera and normalize a single selected result."""

    GALLERY_REQUEST = 62031
    CAMERA_REQUEST = 62032

    def __init__(self, callback):
        self.callback = callback
        self._kind = None
        self._activity = None
        self._camera_path = None
        self._camera_uri = None
        self._bound_callback = self._on_activity_result
        self._result_received = False

    def open(self, kind):
        from android.runnable import run_on_ui_thread
        if self._kind is not None:
            raise RuntimeError("A photo picker is already open.")
        if kind not in ("camera", "gallery"):
            raise ValueError("Unknown photo source.")
        self._kind = kind
        self._result_received = False
        self._launch_ui = run_on_ui_thread(self._launch)
        self._launch_ui()

    def _launch(self):
        try:
            from android import activity as activity_events
            from jnius import autoclass, cast
            Intent = autoclass("android.content.Intent")
            PythonActivity = autoclass("org.kivy.android.PythonActivity")
            self._activity = PythonActivity.mActivity

            if self._kind == "gallery":
                # Native single-photo picker on modern Android; document
                # picker fallback for API 24–32 and unsupported devices.
                BuildVersion = autoclass("android.os.Build$VERSION")
                modern = int(BuildVersion.SDK_INT) >= 33
                intent = Intent("android.provider.action.PICK_IMAGES" if modern
                                else Intent.ACTION_OPEN_DOCUMENT)
                intent.setType("image/*")
                if not modern:
                    intent.addCategory(Intent.CATEGORY_OPENABLE)
                intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                request = self.GALLERY_REQUEST
                activity_events.bind(on_activity_result=self._bound_callback)
                try:
                    self._activity.startActivityForResult(intent, request)
                except Exception:
                    if not modern:
                        raise
                    fallback = Intent(Intent.ACTION_OPEN_DOCUMENT)
                    fallback.setType("image/*")
                    fallback.addCategory(Intent.CATEGORY_OPENABLE)
                    fallback.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                    self._activity.startActivityForResult(fallback, request)
                return

            MediaStore = autoclass("android.provider.MediaStore")
            intent = Intent(MediaStore.ACTION_IMAGE_CAPTURE)
            # APK build has a private FileProvider for full-resolution capture.
            # A source-only update to the old APK falls back to the camera's
            # small thumbnail, explicitly labeled in the UI.
            authority = str(self._activity.getPackageName()) + ".m12photos"
            provider = self._activity.getPackageManager().resolveContentProvider(authority, 0)
            if provider is not None:
                FileProvider = autoclass("androidx.core.content.FileProvider")
                File = autoclass("java.io.File")
                ClipData = autoclass("android.content.ClipData")
                self._camera_path = _android_cache(self._activity, "m12_camera") / (
                    uuid.uuid4().hex + ".jpg")
                self._camera_path.touch(mode=0o600, exist_ok=False)
                self._camera_uri = FileProvider.getUriForFile(
                    self._activity, authority, File(str(self._camera_path)))
                intent.putExtra(MediaStore.EXTRA_OUTPUT,
                                cast("android.os.Parcelable", self._camera_uri))
                intent.setClipData(ClipData.newRawUri("M12 photo", self._camera_uri))
                intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION |
                                Intent.FLAG_GRANT_WRITE_URI_PERMISSION)
            activity_events.bind(on_activity_result=self._bound_callback)
            self._activity.startActivityForResult(intent, self.CAMERA_REQUEST)
        except Exception as exc:
            self._unbind()
            self._finish(None, "Unable to open the photo picker or camera.")

    def _unbind(self):
        try:
            from android import activity
            activity.unbind(on_activity_result=self._bound_callback)
        except Exception:
            pass

    def _finish(self, photo, error=None):
        if self._camera_uri is not None and self._activity is not None:
            try:
                self._activity.revokeUriPermission(self._camera_uri, 3)
            except Exception:
                pass
        if self._camera_path is not None:
            try:
                self._camera_path.unlink(missing_ok=True)
            except OSError:
                pass
        self._camera_uri = None
        self._camera_path = None
        self._kind = None
        self.callback(photo, error)

    def _on_activity_result(self, request_code, result_code, intent):
        expected = self.CAMERA_REQUEST if self._kind == "camera" else self.GALLERY_REQUEST
        if self._kind is None or self._result_received or request_code != expected:
            return
        self._result_received = True
        self._unbind()
        if int(result_code) != -1:
            self._finish(None)
            return

        import threading

        def decode():
            try:
                if request_code == self.CAMERA_REQUEST and self._camera_uri is not None:
                    photo = prepare_android_uri(self._activity, self._camera_uri)
                elif request_code == self.CAMERA_REQUEST:
                    from jnius import cast
                    extras = intent.getExtras() if intent is not None else None
                    bitmap = extras.get("data") if extras is not None else None
                    if bitmap is None:
                        raise ValueError("No camera image returned.")
                    photo = _write_android_bitmap(self._activity,
                        cast("android.graphics.Bitmap", bitmap), preview_only=True)
                else:
                    uri = intent.getData() if intent is not None else None
                    if uri is None:
                        raise ValueError("No photo selected.")
                    photo = prepare_android_uri(self._activity, uri)
                self._finish(photo)
            except Exception:
                self._finish(None, "Could not prepare the selected picture. Try another photo.")
        threading.Thread(target=decode, name="M12PhotoDecode", daemon=True).start()
