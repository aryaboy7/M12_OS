"""Test clockwise UV mapping, aspect fitting, preview/capture consistency."""
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "m12_macos_camera_orientation", ROOT / "utils/macos_camera_orientation.py")
orientation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(orientation)


class MacCameraOrientationTests(unittest.TestCase):
    def test_portrait_frame_defaults_to_clockwise_rotation(self):
        self.assertEqual(orientation.default_quarter_turns((720, 1280)), 1)
        self.assertEqual(orientation.oriented_size((720, 1280), 1), (1280, 720))

    def test_landscape_frame_not_rotated_automatically(self):
        self.assertEqual(orientation.default_quarter_turns((1280, 720)), 0)
        self.assertEqual(orientation.oriented_size((1280, 720), 0), (1280, 720))

    def test_clockwise_uv_geometry_and_four_turns(self):
        # output BL receives original BR; output TL receives original BL.
        uv = (0, 0, 1, 0, 1, 1, 0, 1)
        self.assertEqual(orientation.rotated_uv(uv, 1), (1, 0, 1, 1, 0, 1, 0, 0))
        self.assertEqual(orientation.rotated_uv(uv, 4), uv)

    def test_existing_crop_and_vertical_flip_retained(self):
        uv = (0.1, 0.8, 0.9, 0.8, 0.9, 0.2, 0.1, 0.2)
        self.assertEqual(orientation.rotated_uv(uv, 1), (0.9, 0.8, 0.9, 0.2, 0.1, 0.2, 0.1, 0.8))

    def test_preview_letterbox_keeps_correct_landscape_aspect(self):
        pos, size = orientation.fit_rect((10, 20), (600, 400), (1280, 720))
        self.assertEqual(size, (600, 337.5))
        self.assertEqual(pos, (10, 51.25))

    def test_capture_renders_same_uvs_and_upright_output(self):
        texture = types.SimpleNamespace(size=(720, 1280),
                                        tex_coords=(0, 1, 1, 1, 1, 0, 0, 0))
        graphics = types.ModuleType("kivy.graphics")
        frame = types.SimpleNamespace(tex_coords=None)
        fbo = types.SimpleNamespace(texture=Mock(), draw=Mock())
        class Context:
            def __enter__(self):
                return fbo
            def __exit__(self, *args):
                pass
            def draw(self):
                fbo.draw()
            @property
            def texture(self):
                return fbo.texture
        graphics.Fbo = Mock(return_value=Context())
        graphics.Rectangle = Mock(return_value=frame)
        graphics.Color = Mock()
        graphics.ClearColor = Mock()
        graphics.ClearBuffers = Mock()
        with patch.dict(sys.modules, {"kivy.graphics": graphics}):
            orientation.save_oriented_frame("sample.png", texture, 1)
        graphics.Fbo.assert_called_once_with(size=(1280, 720))
        graphics.Rectangle.assert_called_once_with(texture=texture, pos=(0, 0), size=(1280, 720))
        self.assertEqual(frame.tex_coords, orientation.rotated_uv(texture.tex_coords, 1))
        fbo.draw.assert_called_once()
        fbo.texture.save.assert_called_once_with("sample.png", flipped=True)


if __name__ == "__main__":
    unittest.main()
