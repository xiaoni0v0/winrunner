"""Verify the platform guard without importing the Windows backend."""

import subprocess
import sys
import unittest
from pathlib import Path


class EntryPointTests(unittest.TestCase):
    def test_non_windows_exits_before_importing_windows_code(self) -> None:
        entry = Path(__file__).resolve().parents[1] / "main.py"
        script = """
import builtins
import sys

original_import = builtins.__import__

def guarded_import(name, *args, **kwargs):
    if name == 'ctypes' or name == 'winrunner' or name.startswith('winrunner.'):
        raise AssertionError(f'Unexpected import before platform check: {name}')
    return original_import(name, *args, **kwargs)

entry = sys.argv[1]
with open(entry, 'rb') as source:
    code = compile(source.read(), entry, 'exec')
sys.platform = 'linux'
builtins.__import__ = guarded_import
exec(code, {'__name__': '__main__', '__file__': entry})
"""
        command = (
            [sys.executable, "-c", script, str(entry)]
            if sys.platform == "win32"
            else [sys.executable, str(entry)]
        )
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr.strip(), "WinRunner only supports Windows")
