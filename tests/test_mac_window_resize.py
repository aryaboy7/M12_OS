"""Verify the installed source window policy without creating a Kivy window."""
import ast
from pathlib import Path
import sys
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parents[1]


class WindowResizeTests(TestCase):
    def test_platform_window_policy(self):
        tree = ast.parse((ROOT / "main.py").read_text())
        branches = [
            node for node in tree.body
            if isinstance(node, ast.If) and isinstance(node.test, ast.Name)
            and node.test.id == "IS_LINUX" and any(
                isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and isinstance(n.func.value, ast.Name) and n.func.value.id == "Config"
                and n.func.attr == "set" for n in ast.walk(node)
            )
        ]
        self.assertEqual(len(branches), 1)
        branch = branches[0]
        for platform, expected in (("darwin", "1"), ("win32", "0")):
            calls = {}
            config = type("Config", (), {"set": staticmethod(
                lambda section, key, value: calls.update({key: value}))})
            with mock.patch.object(sys, "platform", platform):
                exec(compile(ast.Module(body=branch.orelse, type_ignores=[]),
                             "main.py", "exec"), {"Config": config})
            self.assertEqual(calls["resizable"], expected)
            self.assertEqual(calls["minimum_width"], "900")
            self.assertEqual(calls["minimum_height"], "650")
            if platform == "darwin":
                self.assertEqual(calls["borderless"], "0")
                self.assertEqual(calls["fullscreen"], "0")
