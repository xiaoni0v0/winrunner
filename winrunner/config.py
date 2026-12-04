"""Local settings for the Windows runner."""

import os
import shutil
import sys
from pathlib import Path

# Replace the placeholder on the deployed machine before starting the runner.
TOKEN = "123456"
HOST = "0.0.0.0"
PORT = 18080
# Keep runtime data alongside main.py, independent of the working directory.
DATA_DIR = Path(__file__).resolve().parents[1] / ".winrunner-data"
DEFAULT_TIMEOUT = 10.0
MAX_REQUEST_BYTES = 1024 * 1024
MAX_HTTP_CONNECTIONS = 64
PROJECT_DRAIN_TIMEOUT = (
    5.0  # Seconds to release HTTP readers / stop work before project deletion.
)

# Aliases map to (absolute executable path, fixed argument tuple).
# Every configured alias must resolve to an executable before startup.
INTERPRETERS = {
    "python": (sys.executable, ("-u",)),
    "python3": (sys.executable, ("-u",)),
    "node": (shutil.which("node.exe"), ()),
}
GIT = shutil.which("git.exe")


def git_bash(git: str | None) -> Path | None:
    """Find Bash inside the same Git for Windows installation, never on PATH."""
    if not git:
        return None
    try:
        path = Path(git).resolve(strict=True)
        if path.parent.name.lower() not in {"bin", "cmd"}:
            return None
        root = path.parent.parent
        if root.name.lower() in {"mingw64", "mingw32", "clangarm64"}:
            root = root.parent
        bash = root / "bin" / "bash.exe"
        # bin/bash.exe launches usr/bin/bash.exe, which needs the MSYS2 runtime.
        # Don't fall back to a PATH/WSL executable or to a launcher alone.
        files = (bash, root / "usr/bin/bash.exe", root / "usr/bin/msys-2.0.dll")
        if all(
            file.is_file() and file.resolve().is_relative_to(root) for file in files
        ):
            return bash
    except OSError:
        pass
    return None


BASH = git_bash(GIT)
SYSTEM32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
CMD = SYSTEM32 / "cmd.exe"
POWERSHELL = SYSTEM32 / "WindowsPowerShell" / "v1.0" / "powershell.exe"
# False skips the PowerShell startup module (quiet progress and UTF-8 defaults)
# if local PowerShell policy does not permit loading script modules.
PS_SUPPRESS_PROGRESS = True
