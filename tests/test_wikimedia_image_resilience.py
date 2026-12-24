"""Headless Wikimedia API regression tests. No live network or credentials."""
import importlib.util
import io
import json
from pathlib import Path
import sys
import types
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
# Load only the relevant modules; other app skills must not start in tests.
def load_isolated():
    base_name = "services.skills.base_skill"
    modules = {}
    for name, path in (("services", ROOT / "services"), ("services.skills", ROOT / "services/skills")):
        mod = types.ModuleType(name)
        mod.__path__ = [str(path)]
        modules[name] = mod
    spec = importlib.util.spec_from_file_location(base_name, ROOT / "services/skills/base_skill.py")
    base = importlib.util.module_from_spec(spec)
    modules[base_name] = base
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(base)
        spec = importlib.util.spec_from_file_location("m12_image_resilience", ROOT / "services/skills/image_skill.py")
        image = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(image)
    return image

image = load_isolated()

BUSY = {"error": {"code": "cirrussearch-too-busy-error",
                  "info": "Search is currently too busy. Please try again later."}}
THUMB = "https://upload.wikimedia.org/wikipedia/commons/thumb/a/b/Bill_Clinton.jpg/960px-Bill_Clinton.jpg"
FILE = {"query": {"pages": [{"ns": 6, "title": "File:Bill Clinton.jpg", "imageinfo": [{
    "url": "https://upload.wikimedia.org/wikipedia/commons/a/b/Bill_Clinton.jpg",
    "thumburl": THUMB, "mime": "image/jpeg", "descriptionurl": "https://commons.wikimedia.org/wiki/File:Bill_Clinton.jpg",
    "thumbwidth": 960, "thumbheight": 1200,
    "extmetadata": {"LicenseShortName": {"value": "Public domain"}, "Artist": {"value": "Photographer"}}
}]}]}}
ARTICLE = {"query": {"pages": [{"ns": 0, "title": "Bill Clinton",
                                "pageimage": "Bill Clinton.jpg", "thumbnail": {"source": THUMB}}]}}

class ImageResilienceTests(unittest.TestCase):
    def setUp(self):
        image.ImageSkill._commons_busy_until = 0.0
        self.skill = image.ImageSkill()
        self.calls = []

    def response(self, *payloads):
        iterator = iter(payloads)
        def open_(request, **kwargs):
            self.calls.append((urlsplit(request.full_url).hostname, parse_qs(urlsplit(request.full_url).query), kwargs))
            return io.BytesIO(json.dumps(next(iterator)).encode())
        return patch.object(image.urllib.request, "urlopen", side_effect=open_)

    def test_normal_commons_search_unchanged(self):
        with self.response(FILE):
            result = self.skill.handle("Show me a picture of Bill Clinton", None)
        self.assertEqual(result.action, "show_image_gallery")
        self.assertEqual(len(result.data["images"]), 1)
        self.assertEqual(self.calls[0][1]["generator"], ["search"])
        self.assertFalse(result.data["images"][0].get("article_fallback"))

    def test_real_busy_error_uses_exact_article_then_commons_file(self):
        with self.response(BUSY, ARTICLE, FILE):
            result = self.skill.handle("Show me a picture of Bill Clinton", None)
        self.assertEqual(result.action, "show_image_gallery")
        self.assertIn("temporarily busy", result.answer)
        item = result.data["images"][0]
        self.assertTrue(item["article_fallback"])
        self.assertEqual(item["image_url"], THUMB)
        self.assertEqual(item["license"], "Public domain")
        self.assertEqual(self.calls[1][0], "en.wikipedia.org")
        self.assertEqual(self.calls[1][1]["titles"], ["Bill Clinton"])
        self.assertEqual(self.calls[1][1]["pilicense"], ["free"])
        self.assertNotIn("generator", self.calls[1][1])
        self.assertEqual(self.calls[2][1]["titles"], ["File:Bill Clinton.jpg"])
        self.assertNotIn("generator", self.calls[2][1])

    def test_new_thumbnail_host_is_allowed_in_article_fallback(self):
        from copy import deepcopy
        url = THUMB.replace("upload.wikimedia.org", "thumb.wikimedia.org") + "?utm_source=commons.wikimedia.org"
        article, files = deepcopy(ARTICLE), deepcopy(FILE)
        article["query"]["pages"][0]["thumbnail"]["source"] = url
        files["query"]["pages"][0]["imageinfo"][0]["thumburl"] = url
        with self.response(BUSY, article, files):
            result = self.skill.handle("Show me a picture of Bill Clinton", None)
        self.assertEqual(result.action, "show_image_gallery")
        self.assertEqual(result.data["images"][0]["image_url"], url)

    def test_busy_without_fallback_is_not_no_results(self):
        missing = {"query": {"pages": [{"ns": 0, "title": "Bill Clinton", "missing": True}]}}
        with self.response(BUSY, missing):
            result = self.skill.handle("Show me a picture of Bill Clinton", None)
        self.assertEqual(result.data["type"], "image_busy")
        self.assertIn("temporarily busy", result.answer)
        self.assertIsNone(result.action)

    def test_ambiguous_or_noncommons_article_image_rejected(self):
        for extra in ({"pageprops": {"disambiguation": ""}},
                      {"thumbnail": {"source": "https://upload.wikimedia.org/wikipedia/en/example.jpg"}}):
            image.ImageSkill._commons_busy_until = 0
            article = {"query": {"pages": [dict(ARTICLE["query"]["pages"][0], **extra)]}}
            with self.response(BUSY, article):
                result = self.skill.handle("Show me a picture of Bill Clinton", None)
            self.assertEqual(result.data["type"], "image_busy")

    def test_other_api_error_is_reported_not_swallowed(self):
        with self.response({"error": {"code": "badvalue", "info": "invalid parameter"}}):
            result = self.skill.handle("Show me a picture of Bill Clinton", None)
        self.assertEqual(result.data["type"], "image_error")
        self.assertIn("badvalue", result.data["error"])
        self.assertEqual(len(self.calls), 1)

    def test_genuine_empty_search_stays_empty(self):
        with self.response({"batchcomplete": True}):
            result = self.skill.handle("Show me a picture of Bill Clinton", None)
        self.assertEqual(result.data["type"], "image_not_found")
        self.assertEqual(len(self.calls), 1)

    def test_more_pictures_does_not_keep_returning_same_fallback(self):
        with self.response(BUSY, ARTICLE, FILE, ARTICLE, FILE):
            self.skill.handle("Show me a picture of Bill Clinton", None)
            result = self.skill.handle("More pictures", None)
        self.assertEqual(result.data["type"], "image_busy")
        self.assertEqual(sum("generator" in params for _, params, _ in self.calls), 1)

    def test_search_retries_after_cooldown(self):
        with self.response(BUSY, ARTICLE, FILE):
            self.skill.handle("Show me a picture of Bill Clinton", None)
        image.ImageSkill._commons_busy_until = 0.0
        with self.response(FILE):
            result = self.skill.handle("Show me a picture of Bill Clinton", None)
        self.assertFalse(result.data["images"][0].get("article_fallback"))

    def test_multi_subject_outage_does_not_misreport_no_matches(self):
        missing = {"query": {"pages": [{"ns": 0, "missing": True}]}}
        with self.response(BUSY, missing, missing):
            result = self.skill._handle_subject_gallery(["Bill Clinton", "Franklin Roosevelt"])
        self.assertEqual(result.data["type"], "image_busy")

if __name__ == "__main__":
    unittest.main()
