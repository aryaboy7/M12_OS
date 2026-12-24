"""macOS webcam orientation: the preview and captured frame use the same UV map.

The helpers are importable with no Kivy/OpenGL context for headless tests.
Only the macOS camera dialog instantiates the widget.
"""


def default_quarter_turns(size):
    """AVFoundation can return a sideways portrait-sized desktop webcam frame."""
    width, height = size
    return 1 if 0 < width < height else 0


def rotated_uv(tex_coords, quarter_turns):
    """Clockwise rotation of a Kivy quad (BL, BR, TR, TL texture coordinates)."""
    coords = tuple(tex_coords)
    if len(coords) != 8:
        raise ValueError("A camera texture needs four UV corners")
    start = 2 * (int(quarter_turns) % 4)
    return coords[start:] + coords[:start]


def oriented_size(size, quarter_turns):
    width, height = size
    return (height, width) if int(quarter_turns) % 2 else (width, height)


def fit_rect(pos, bounds, size):
    """Fit the oriented frame in the available preview widget, without stretching."""
    x, y = pos
    available_width, available_height = bounds
    width, height = size
    if min(available_width, available_height, width, height) <= 0:
        return (x, y), (0, 0)
    scale = min(available_width / width, available_height / height)
    width, height = width * scale, height * scale
    return (x + (available_width - width) / 2, y + (available_height - height) / 2), (width, height)


def save_oriented_frame(path, texture, quarter_turns):
    """Render the exact preview UVs into a correctly sized framebuffer once.

    The FBO has OpenGL's bottom-left pixel origin; flipped=True saves a normal
    top-left-origin image. No per-frame CPU readback or changes to the camera
    texture's own orientation are required.
    """
    from kivy.graphics import Fbo, ClearColor, ClearBuffers, Color, Rectangle
    size = tuple(int(value) for value in oriented_size(texture.size, quarter_turns))
    if min(size) <= 0:
        raise ValueError("Camera frame is empty")
    coords = rotated_uv(texture.tex_coords, quarter_turns)
    fbo = Fbo(size=size)
    with fbo:
        ClearColor(0, 0, 0, 1)
        ClearBuffers()
        Color(1, 1, 1, 1)
        frame = Rectangle(texture=texture, pos=(0, 0), size=size)
        frame.tex_coords = coords
    fbo.draw()
    fbo.texture.save(str(path), flipped=True)


def create_macos_camera_preview():
    """Create a GPU-backed preview with a manual rotation override if needed."""
    from kivy.graphics import Color, Rectangle
    from kivy.uix.widget import Widget

    class MacCameraPreview(Widget):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.source = None
            self.manual_turns = None
            self.turns = 0
            with self.canvas:
                Color(1, 1, 1, 1)
                self.frame = Rectangle(pos=self.pos, size=(0, 0))
            self.bind(pos=self._layout_frame, size=self._layout_frame)

        def _layout_frame(self, *_):
            if self.source is None:
                self.frame.size = (0, 0)
                return
            self.frame.pos, self.frame.size = fit_rect(
                self.pos, self.size, oriented_size(self.source.size, self.turns))

        def refresh(self, texture):
            if texture is None or min(texture.size) <= 0:
                return False
            self.source = texture
            self.turns = (default_quarter_turns(texture.size)
                          if self.manual_turns is None else self.manual_turns)
            if self.frame.texture is not texture:
                self.frame.texture = texture
            self.frame.tex_coords = rotated_uv(texture.tex_coords, self.turns)
            self._layout_frame()
            self.canvas.ask_update()
            return True

        def rotate(self, *_):
            if self.source is None:
                return
            self.manual_turns = (self.turns + 1) % 4
            self.refresh(self.source)

        def save(self, path):
            if self.source is None:
                raise ValueError("No camera frame available")
            save_oriented_frame(path, self.source, self.turns)

        def release(self):
            self.source = None
            self.frame.texture = None
            self.frame.size = (0, 0)

    return MacCameraPreview()
