"""Desktop thumbnail picker: local thumbnails and explicit picture attachment."""
import ast
import importlib.util
import io
from pathlib import Path
import queue
import sys
import tempfile
import threading
import types
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("m12_gallery_photos", ROOT / "services/photo_attachment.py")
photos = importlib.util.module_from_spec(spec)
spec.loader.exec_module(photos)


class ThumbnailTests(unittest.TestCase):
    def test_only_folders_and_supported_images_sorted_case_insensitively(self):
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            for name in ("z-folder", "A-folder", ".hidden"):
                (directory/name).mkdir()
            for name in ("C.JPG", "a.png", "b.WeBp", "document.txt", ".private.jpg"):
                (directory/name).write_bytes(b"test")
            entries = photos.desktop_gallery_entries(directory)
            self.assertEqual([(p.name, f) for p, f in entries],
                             [("A-folder",True), ("z-folder",True), ("a.png",False),
                              ("b.WeBp",False), ("C.JPG",False)])

    def test_thumbnail_is_bounded_and_original_unchanged(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as td:
            original = Path(td)/"picture.PNG"
            Image.new("RGBA", (2000, 1000), (255, 0, 0, 128)).save(original)
            before = original.read_bytes()
            jpeg = photos.prepare_gallery_thumbnail(original)
            with Image.open(io.BytesIO(jpeg)) as thumbnail:
                self.assertEqual(thumbnail.size, (256, 128))
                self.assertEqual(thumbnail.format, "JPEG")
            self.assertEqual(original.read_bytes(), before)
            self.assertEqual(list(Path(td).iterdir()), [original])

    def test_exif_orientation_is_applied(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as td:
            original = Path(td)/"portrait.jpg"
            image = Image.new("RGB",(400,200),"green")
            exif = image.getexif()
            exif[274] = 6
            image.save(original, exif=exif)
            with Image.open(io.BytesIO(photos.prepare_gallery_thumbnail(original))) as thumb:
                self.assertGreater(thumb.height,thumb.width)
                self.assertFalse(thumb.getexif())

    def test_invalid_file_is_not_a_thumbnail(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)/"corrupt.jpg"
            path.write_text("not an image")
            with self.assertRaises(Exception):
                photos.prepare_gallery_thumbnail(path)

    def test_non_image_extension_not_decoded(self):
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/"file.txt"
            path.write_text("test")
            with self.assertRaises(ValueError):
                photos.prepare_gallery_thumbnail(path)


class GalleryUiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home=Path(temp.name)
        self.pictures=self.home/"Pictures"
        self.pictures.mkdir()
        self.folder=self.pictures/"Album"
        self.folder.mkdir()
        self.image=self.pictures/"sample.jpg"
        self.image.write_bytes(b"image")
        self.other=self.folder/"inside.png"
        self.other.write_bytes(b"image")
        widgets, tasks, callbacks = [], [], []
        self.widgets, self.tasks, self.callbacks = widgets, tasks, callbacks

        class Widget:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)
                self.handlers = {}
                self.children = []
                self.pos, self.size = (0,0),(100,100)
                self.texture = None
                widgets.append(self)
            def add_widget(self, child):
                self.children.append(child)
            def clear_widgets(self):
                self.children.clear()
            def bind(self, **handlers):
                self.handlers.update(handlers)
            def setter(self, field):
                return lambda instance,value: setattr(self,field,value)
            def open(self):
                self.opened = True
            def dismiss(self):
                self.opened = False
                self.handlers["on_dismiss"](self)
        class Task:
            def __init__(self,target,**kwargs):
                self.target=target
            def start(self):
                tasks.append(self.target)
        module = types.ModuleType("kivy.core.image")
        module.Image = lambda fp, **kwargs: SimpleNamespace(texture=fp.read())
        self.enterContext(patch.dict(sys.modules,{"kivy.core.image":module}))
        self.enterContext(patch.object(Path,"home",return_value=self.home))
        path=ROOT/"screens/ai_screen.py"
        tree=ast.parse(path.read_text())
        node=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="AIScreen")
        ns=dict(Screen=object,Path=Path,BoxLayout=Widget,Button=Widget,TextInput=Widget,
                ScrollView=Widget,GridLayout=Widget,Label=Widget,Image=Widget,Popup=Widget,
                height=lambda n:n,font=lambda n:n,threading=SimpleNamespace(Event=threading.Event,Thread=Task),
                queue=queue,Clock=SimpleNamespace(schedule_once=lambda cb, delay: callbacks.append(cb)),
                desktop_gallery_entries=photos.desktop_gallery_entries,
                prepare_gallery_thumbnail=Mock(return_value=b"thumb"))
        exec(compile(ast.Module(body=[node],type_ignores=[]),str(path),"exec"),ns)
        s=self.s=ns["AIScreen"].__new__(ns["AIScreen"])
        s._prepare_desktop_photo=Mock()
        s._finish_photo_selection=Mock()
        self.prepare_thumbnail=ns["prepare_gallery_thumbnail"]

    def widget(self, **attrs):
        return next(w for w in reversed(self.widgets)
                    if all(getattr(w,k,None)==v for k,v in attrs.items()))

    def test_gallery_thumbnail_tile_explicit_attach(self):
        self.s._open_desktop_gallery()
        self.assertEqual(len(self.tasks),1)
        self.assertTrue(self.widget(text="Attach").disabled)
        name=self.widget(text="sample.jpg")
        panel=next(w for w in self.widgets if name in w.children)
        tile=next(w for w in self.widgets if panel in w.children)
        tile.handlers["on_release"](tile)
        self.assertFalse(self.widget(text="Attach").disabled)
        self.s._prepare_desktop_photo.assert_not_called()
        attach=self.widget(text="Attach")
        attach.handlers["on_release"](attach)
        self.s._prepare_desktop_photo.assert_called_once_with(self.image)
        self.s._finish_photo_selection.assert_not_called()

    def test_navigate_folder_then_cancel_preserves_pending_picture(self):
        self.s._open_desktop_gallery()
        folder=self.widget(text="Folder\nAlbum")
        folder.handlers["on_release"](folder)
        self.assertIsNotNone(self.widget(text="inside.png"))
        self.assertTrue(self.widget(text="Attach").disabled)
        cancel=self.widget(text="Cancel")
        cancel.handlers["on_release"](cancel)
        self.s._finish_photo_selection.assert_called_once_with(None,None)
        self.s._prepare_desktop_photo.assert_not_called()

    def test_pagination_limits_current_page_and_next_works(self):
        for i in range(40):
            (self.pictures/f"extra-{i:02}.png").write_bytes(b"image")
        self.s._open_desktop_gallery()
        grid=self.widget(cols=4)
        self.assertEqual(len(grid.children),36)
        self.assertIsNotNone(self.widget(text="1 / 2"))
        next_button=self.widget(text="Next")
        next_button.handlers["on_release"](next_button)
        self.assertEqual(len(grid.children),6)
        self.assertIsNotNone(self.widget(text="2 / 2"))
        self.assertTrue(next_button.disabled)
        self.assertTrue(self.widget(text="Attach").disabled)

if __name__=="__main__":
    unittest.main()
