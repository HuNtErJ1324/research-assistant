"""Stand-ins for the command-line tools the app runs (claude, gh, tailscale) in tests.

A fake is a Python script run by the test interpreter through a small launcher next to it: a `.cmd` file on
Windows, a `/bin/sh` script elsewhere. So it works on every OS, and no test depends on /bin/false or on a
shell being able to run the script directly.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def write_fake_cli(directory: Path, name: str, body: str) -> Path:
    """Write a fake executable `name` running the Python `body` (sys is imported); returns its path."""
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / f"{name}.py"
    script.write_text("import sys\n" + body + "\n", encoding="utf-8")
    if os.name == "nt":
        launcher = directory / f"{name}.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")   # text mode: CRLF
    else:
        launcher = directory / name
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)
    return launcher
