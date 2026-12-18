"""Credential round-trip regression; synthetic values and temporary files only."""
import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "services/api_key_manager.py"


def load_manager():
    kivy = types.ModuleType("kivy")
    kivy_app = types.ModuleType("kivy.app")
    kivy_utils = types.ModuleType("kivy.utils")
    kivy_app.App = type("App", (), {"get_running_app": staticmethod(lambda: None)})
    kivy_utils.platform = "android"
    spec = importlib.util.spec_from_file_location("m12_test_api_key_manager", SOURCE)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"kivy": kivy, "kivy.app": kivy_app, "kivy.utils": kivy_utils}):
        spec.loader.exec_module(module)
    return module.APIKeyManager


class APIKeyJSONTests(unittest.TestCase):
    def test_save_load_and_replace(self):
        manager = load_manager()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ai_credentials.json"
            with patch.object(manager, "credentials_file", return_value=path):
                for key in ("dummy-first-key", "dummy-replacement-key"):
                    self.assertTrue(manager.save_api_key(key))
                    self.assertEqual(json.loads(path.read_text())["openai_api_key"], key)
                    self.assertEqual(manager.load_private_key(), key)
                    self.assertEqual(manager.get_api_key(), key)
                    self.assertTrue(manager.has_key())
                    self.assertEqual(manager.key_source(), "Android private storage")
                self.assertFalse(path.with_suffix(".tmp").exists())

    def test_resaving_replaces_old_malformed_json(self):
        manager = load_manager()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ai_credentials.json"
            path.write_text(json.dumps({"openai_api_key": "dummy-old-key"}) + r"\n")
            with patch.object(manager, "credentials_file", return_value=path):
                self.assertEqual(manager.load_private_key(), "")
                self.assertTrue(manager.save_api_key("dummy-new-key"))
                self.assertEqual(manager.load_private_key(), "dummy-new-key")
                self.assertTrue(manager.has_key())


if __name__ == "__main__":
    unittest.main()
