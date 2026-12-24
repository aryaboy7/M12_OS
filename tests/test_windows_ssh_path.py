"""Headless checks for Windows SSH user PATH recovery and transport."""
import base64
from pathlib import Path
import os
import re
import sys
import types
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import remote_builder as remote


def decoded(command):
    encoded = re.search(r"b64decode\('([^']+)'\)", command[-1]).group(1)
    return base64.b64decode(encoded).decode()


class WindowsSSHPathTests(unittest.TestCase):
    def test_windows_command_restores_path_before_payload(self):
        with patch.object(remote.shutil, "which", return_value="/usr/bin/ssh"):
            cmd = remote.ssh_command("windows", "m12-windows", "print(123)")
            self.assertIn(r"%LOCALAPPDATA%\Programs\Python\Launcher", cmd[-1])
            self.assertIn("&& py -3.12", cmd[-1])
            self.assertIn("StrictHostKeyChecking=yes", cmd)
            self.assertIn("ForwardAgent=no", cmd)
            self.assertEqual(decoded(cmd), remote.WINDOWS_USER_ENV + "\nprint(123)")
            self.assertNotIn("powershell", cmd[-1].lower())
            compile(decoded(cmd), "<windows-ssh>", "exec")

    def test_registry_user_path_is_appended_only_to_process(self):
        registry = types.ModuleType("winreg")
        registry.HKEY_CURRENT_USER = object()
        registry.OpenKey = Mock()
        registry.OpenKey.return_value = unittest.mock.MagicMock()
        registry.QueryValueEx = Mock(return_value=(r"%LOCALAPPDATA%\UserTools;C:\System", 2))
        registry.ExpandEnvironmentStrings = lambda p: p.replace("%LOCALAPPDATA%", r"C:\Users\Dummy\AppData\Local")
        with patch.dict(sys.modules, {"winreg": registry}), patch.dict(os.environ,
            {"PATH": r"C:\System", "LOCALAPPDATA": r"C:\Users\Dummy\AppData\Local",
             "USERPROFILE": r"C:\Users\Dummy"}, clear=True):
            exec(remote.WINDOWS_USER_ENV, {})
            self.assertTrue(os.environ["PATH"].startswith(r"C:\System;C:\Users\Dummy\AppData\Local\UserTools"))
            self.assertEqual(os.environ["PATH"].count(r"C:\System"), 1)
            registry.OpenKey.assert_called_once_with(registry.HKEY_CURRENT_USER, "Environment")
            registry.QueryValueEx.assert_called_once()

    def test_mac_has_no_windows_environment_prelude(self):
        with patch.object(remote.shutil, "which", return_value="/usr/bin/ssh"):
            cmd = remote.ssh_command("macos", "m12-mac", "print(123)")
            self.assertEqual(decoded(cmd), "print(123)")
            self.assertIn("/opt/homebrew/bin/uv", cmd[-1])

    def test_preflight_checks_tools_before_version_change(self):
        with patch.object(remote.shutil, "which", return_value="/usr/bin/ssh"), \
             patch.object(remote.subprocess, "run") as run:
            remote.preflight("windows", "m12-windows")
            body = decoded(run.call_args.args[0])
            self.assertIn("shutil.which('uv')", body)
            self.assertIn("Inno Setup 6", body)
            compile(body, "<windows-preflight>", "exec")
