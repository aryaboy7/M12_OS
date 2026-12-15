"""Private, temporary photo attachments. No network requests in this module."""
import base64
import os
import tempfile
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
