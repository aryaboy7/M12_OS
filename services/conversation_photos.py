"""Memory-only conversation photo review; no paths, persistence or network."""
import re
from collections import OrderedDict

MAX_PHOTOS = 8
MAX_BYTES = 20 * 1024 * 1024
MAX_PHOTO_BYTES = 5 * 1024 * 1024
LOCAL_PHOTO_TOOL = "__M12_SHOW_UPLOADED_PHOTO__"


class ConversationPhotos:
    """Own bounded copies of the normalized JPEG actually sent by the owner."""
    def __init__(self, max_items=MAX_PHOTOS, max_bytes=MAX_BYTES):
        self._items = OrderedDict()
        self.max_items = max_items
        self.max_bytes = max_bytes
        self.revision = 0

    def remember(self, index, path):
        if not isinstance(index, int) or index < 0:
            raise ValueError("Invalid chat block")
        with path.open("rb") as stream:
            payload = stream.read(MAX_PHOTO_BYTES + 1)
        if (len(payload) > min(MAX_PHOTO_BYTES, self.max_bytes)
                or not payload.startswith(b"\xff\xd8\xff") or not payload.endswith(b"\xff\xd9")):
            raise ValueError("Invalid prepared JPEG")
        self._items.pop(index, None)
        self._items[index] = payload
        while len(self._items) > self.max_items or sum(map(len, self._items.values())) > self.max_bytes:
            self._items.popitem(last=False)
        self.revision += 1

    def indices(self):
        return tuple(self._items)

    def get(self, index):
        return self._items.get(index)

    def latest(self):
        return next(reversed(self._items), None)

    def clear(self):
        self._items.clear()
        self.revision += 1


def is_local_photo_request(text):
    """Conservative English/Russian local-photo intent, never a public subject."""
    if text == LOCAL_PHOTO_TOOL:
        return True
    text = str(text or "").casefold().replace("ё", "е")
    text = re.sub(r"[^a-zа-я0-9\s]+", " ", text)
    text = " ".join(text.split())
    # Exact photo references only. "Show me a picture of Clinton" stays public.
    english = (
        r"(?:(?:can|could|would|will) you )?(?:please )?"
        r"(?:show|display|open|bring up|view) (?:me )?"
        r"(?:(?:our|my|the|this|that) (?:(?:last|latest|most recent|uploaded|attached|sent|same|previous) )*"
        r"(?:photo|photograph|picture|image)|(?:last|latest|uploaded|attached) (?:photo|photograph|picture|image))"
        r"(?: (?:that )?(?:i|we) (?:just )?(?:uploaded|attached|sent|took))?(?: again)?(?: please)?"
    )
    russian = (
        r"(?:(?:ты|вы) )?(?:(?:можешь|можете|могли бы|можно) )?"
        r"(?:пожалуйста )?(?:покажи|покажите|показать|открой|откройте|открыть|отобрази|отобразить) "
        r"(?:мне )?(?:(?:мою|нашу|эту|ту|последнюю|загруженную|прикрепленную|отправленную|предыдущую|"
        r"мое|наше|это|то|последнее|загруженное|прикрепленное|отправленное|предыдущее|"
        r"мой|этот|последний|загруженный|прикрепленный|отправленный) )+"
        r"(?:фотографию|фото|картинку|изображение|снимок)(?: еще раз)?(?: пожалуйста)?"
    )
    return bool(re.fullmatch(english, text) or re.fullmatch(russian, text))


def create_photo_thumbnail(payload, callback, row_height):
    """Decode in Kivy without disk/cache paths. Click/tap through ButtonBehavior."""
    import io
    from kivy.core.image import Image as CoreImage
    from kivy.uix.behaviors import ButtonBehavior
    from kivy.uix.image import Image

    class ClickablePhoto(ButtonBehavior, Image):
        pass

    core = CoreImage(io.BytesIO(payload), ext="jpg", nocache=True)
    photo = ClickablePhoto(texture=core.texture, size_hint=(1, None),
                           height=row_height, fit_mode="contain", nocache=True)
    photo._m12_core = core
    photo.bind(on_release=callback)
    return photo
