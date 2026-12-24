"""Headless image download and platform-scoping regression tests."""
import ast
import importlib.util
import io
from pathlib import Path
import unittest
from unittest.mock import patch, MagicMock
from urllib.error import HTTPError

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("m12_mac_images", ROOT / "utils/macos_image_search.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

URL = "https://thumb.wikimedia.org/wikipedia/commons/thumb/d/d3/Bill_Clinton.jpg/1280px-Bill_Clinton.jpg"
ORIGINAL = "https://upload.wikimedia.org/wikipedia/commons/d/d3/Bill_Clinton.jpg"


def jpeg(size=(32, 24)):
    buffer = io.BytesIO()
    Image.new("RGB", size, "green").save(buffer, format="JPEG")
    return buffer.getvalue()


class ImageSearchTests(unittest.TestCase):
    def test_new_cdn_and_tracking(self):
        signed = URL + "?utm_source=commons.wikimedia.org&token=x%2By&utm_campaign=imageinfo&size=1280"
        self.assertEqual(module.normalize_image_url(signed), URL + "?token=x%2By&size=1280")
        self.assertEqual(module.normalize_image_url(ORIGINAL), ORIGINAL)

    def test_untrusted_urls(self):
        for bad in ("http://thumb.wikimedia.org/wikipedia/commons/a.jpg",
                    "https://thumb.wikimedia.org.evil.test/wikipedia/commons/a.jpg",
                    "https://user@thumb.wikimedia.org/wikipedia/commons/a.jpg",
                    "https://thumb.wikimedia.org:123/wikipedia/commons/a.jpg",
                    "https://upload.wikimedia.org/wikipedia/en/a.jpg",
                    "file:///etc/passwd"):
            with self.subTest(url=bad), self.assertRaises(ValueError):
                module.normalize_image_url(bad)

    def test_redirect_must_be_trusted(self):
        handler = module._CommonsRedirect()
        with self.assertRaises(ValueError):
            handler.redirect_request(module.urllib.request.Request(URL), None, 302, "Found", {},
                                     "https://evil.test/a.jpg")

    def test_fetch_with_bundled_ca_and_user_agent(self):
        response = io.BytesIO(jpeg())
        response.headers = {"Content-Type": "image/jpeg"}
        opener = MagicMock()
        opener.open.return_value = response
        with patch.object(module.urllib.request, "build_opener", return_value=opener) as builder, \
             patch.object(module.ssl, "create_default_context", wraps=module.ssl.create_default_context) as context:
            result = module.fetch_preview({"image_url": URL + "?utm_source=commons.wikimedia.org"})
        self.assertEqual(context.call_args.kwargs["cafile"], module.certifi.where())
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, URL)
        self.assertEqual(request.get_header("User-agent"), module.USER_AGENT)
        self.assertIsInstance(builder.call_args.args[1], module._CommonsRedirect)
        with Image.open(io.BytesIO(result)) as image:
            self.assertEqual(image.size, (32, 24))
            self.assertEqual(image.format, "PNG")

    def test_thumbnail_failure_can_use_original(self):
        with patch.object(module, "_fetch", side_effect=[HTTPError(URL, 404, "missing", {}, None), jpeg()]) as fetch:
            module.fetch_preview({"image_url": URL, "original_url": ORIGINAL})
        self.assertEqual([c.args[0] for c in fetch.call_args_list], [URL, ORIGINAL])

    def test_rate_limit_is_not_retried(self):
        with patch.object(module, "_fetch", side_effect=HTTPError(URL, 429, "busy", {}, None)) as fetch:
            with self.assertRaises(HTTPError):
                module.fetch_preview({"image_url": URL, "original_url": ORIGINAL})
        self.assertEqual(fetch.call_count, 1)

    def test_size_and_content_type_limits(self):
        for headers, payload in (({"Content-Type": "text/html"}, b"not an image"),
                                 ({"Content-Type": "image/jpeg", "Content-Length": str(module.MAX_BYTES + 1)}, b"x"),
                                 ({"Content-Type": "image/jpeg"}, b"12345")):
            response = io.BytesIO(payload)
            response.headers = headers
            opener = MagicMock()
            opener.open.return_value = response
            with patch.object(module.urllib.request, "build_opener", return_value=opener), \
                 patch.object(module, "MAX_BYTES", 4), self.assertRaises(ValueError):
                module._fetch(URL)

    def test_decode_rejects_large_pixel_count_and_resizes(self):
        with patch.object(module, "MAX_PIXELS", 10), self.assertRaises(ValueError):
            module._decode_preview(jpeg())
        with patch.object(module, "MAX_EDGE", 16):
            with Image.open(io.BytesIO(module._decode_preview(jpeg()))) as image:
                self.assertEqual(image.size, (16, 12))

    def test_both_popups_use_mac_only_route(self):
        text = (ROOT / "screens/ai_screen.py").read_text()
        tree = ast.parse(text)
        for name in ("open_image_gallery_popup", "open_single_image_popup"):
            with self.subTest(name=name):
                node = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)
                checks = [n for n in ast.walk(node) if isinstance(n, ast.If) and
                          ast.unparse(n.test) == "platform == 'macosx'"]
                self.assertEqual(len(checks), 1)
                self.assertIn("create_mac_search_preview(item)", ast.unparse(checks[0]))
                self.assertIn("AsyncImage", ast.unparse(checks[0].orelse[0]))


if __name__ == "__main__":
    unittest.main()
