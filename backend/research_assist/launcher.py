"""`research-assist up`: run everything on this machine with one command.

Builds the web app when frontend/dist is missing or older than its sources (needs Node.js; skipped when
RA_FRONTEND_DIST points elsewhere), then serves the API, the web app, the jobs and scheduler and MCP on
one port, says which optional tools it found, and opens the browser once the server answers. A first
start loads the sample library (demo.py) unless RA_DEMO=0.

In the Docker image `serve` uses announce_in_container() instead: uvicorn's own "running on
http://0.0.0.0:8484" is the container's address, so once the server answers it says which address to open
on the host (the port compose publishes, RA_PUBLISHED_PORT) and how to sign the agent harness in.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from .config import REPO_ROOT, Config

FRONTEND = REPO_ROOT / "frontend"
# What a build depends on: newer than dist/index.html means the build is stale.
_BUILD_INPUTS = ("src", "public", "index.html", "package.json", "package-lock.json", "vite.config.ts",
                 "tsconfig.json")
# The build tools' own requirement (vite, rolldown, @vitejs/plugin-react: ^20.19.0 || >=22.12.0).
NODE_REQUIREMENT = "Node.js 20.19+ or 22.12+"
DOCKER_CLAUDE = "docker compose exec -it research-assist claude"


def _say(msg: str = "") -> None:
    print(msg, file=sys.stderr, flush=True)


def _newest_mtime(paths: list[Path]) -> float:
    newest = 0.0
    for p in paths:
        if p.is_dir():
            for f in p.rglob("*"):
                if f.is_file():
                    newest = max(newest, f.stat().st_mtime)
        elif p.is_file():
            newest = max(newest, p.stat().st_mtime)
    return newest


def build_needed(dist: Path, frontend: Path = FRONTEND) -> bool:
    """dist has no index.html, or a source file changed after the last build."""
    index = dist / "index.html"
    if not index.is_file():
        return True
    return _newest_mtime([frontend / n for n in _BUILD_INPUTS]) > index.stat().st_mtime


def node_supported(version: str) -> bool:
    """Whether `node --version` output (e.g. "v22.13.0") meets NODE_REQUIREMENT; True when it can't tell."""
    m = re.match(r"v?(\d+)\.(\d+)", version.strip())
    if m is None:
        return True
    major, minor = int(m[1]), int(m[2])
    return (major == 20 and minor >= 19) or (major == 22 and minor >= 12) or major >= 23


def _node_version() -> str | None:
    node = shutil.which("node")
    if node is None:
        return None
    try:
        out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def build_frontend(frontend: Path = FRONTEND) -> bool:
    """npm ci (when node_modules is missing or older than the lockfile) + npm run build."""
    npm = shutil.which("npm")
    if npm is None:
        return False
    version = _node_version()
    if version is not None and not node_supported(version):
        _say(f"Node.js {version} is too old to build the web app: it needs {NODE_REQUIREMENT} (the current LTS "
             "is a good choice, from https://nodejs.org), or run everything in Docker with `docker compose up`.")
        return False
    lock = frontend / "package-lock.json"
    installed = frontend / "node_modules" / ".package-lock.json"
    steps: list[list[str]] = []
    if not installed.is_file() or (lock.is_file() and lock.stat().st_mtime > installed.stat().st_mtime):
        steps.append([npm, "ci", "--no-audit", "--no-fund"])
    steps.append([npm, "run", "build"])
    for cmd in steps:
        _say(f"$ {' '.join(['npm', *cmd[1:]])}")
        if subprocess.run(cmd, cwd=frontend).returncode != 0:
            return False
    return True


def ensure_frontend(cfg: Config, *, build: bool) -> bool:
    """A usable web app in cfg.frontend_dist (building it here when possible). False: none to serve."""
    dist = cfg.frontend_dist
    ours = dist.resolve() == (FRONTEND / "dist").resolve() and (FRONTEND / "package.json").is_file()
    if not ours or not build or not build_needed(dist):
        return (dist / "index.html").is_file()
    have = (dist / "index.html").is_file()
    _say("Building the web app (first run, or its sources changed)...")
    if build_frontend():
        return True
    if shutil.which("npm") is None:
        _say(f"Node.js (npm) isn't installed, so the web app can't be built here: get {NODE_REQUIREMENT} (the "
             "current LTS is a good choice) from https://nodejs.org, or run everything in Docker with "
             "`docker compose up`.")
    else:
        _say("The web app build failed (see above).")
    if have:
        _say("Serving the previous build.")
    return have


def port_free(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def direct_url(host: str, port: int) -> str:
    """The address a program on this machine connects to (an IP: "localhost" may resolve to ::1 first,
    which an IPv4-only bind, or Docker's 127.0.0.1 publish, refuses)."""
    h = host.strip().strip("[]")
    if h in ("", "0.0.0.0", "localhost") or h.startswith("127."):
        return f"http://127.0.0.1:{port}"
    if h in ("::", "::1"):
        return f"http://[::1]:{port}"
    return f"http://{h}:{port}"


def _claude_line(*, docker: bool = False) -> str:
    from . import claude_cli

    state, _ = claude_cli.connection_state()
    login = f"run `{DOCKER_CLAUDE if docker else 'claude'}`, then /login"
    return {
        "ready": "signed in (alphaXiv sync and AI features on)",
        "no_connector": "signed in, but the alphaXiv connector failed last time (see Settings > Agent harness)",
        "signed_out": f"installed, not signed in: {login} (alphaXiv and AI features are off until then)",
        "missing": "not found: install the harness, Claude Code, for alphaXiv sync and AI features "
                   "(everything else works)",
    }[state]


def _tool_lines(cfg: Config) -> list[tuple[str, str]]:
    from . import fulltext

    pdf = "found" if fulltext.pdftotext_available() else "not found: install poppler for full-text passage search"
    git = "found" if shutil.which("git") else "not found: needed only for git document sources"
    return [("Harness", _claude_line()), ("pdftotext", pdf), ("git", git)]


def _wait_until_up(health: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health, timeout=2) as r:  # noqa: S310 - our own server
                if r.status == 200:
                    return True
        except OSError:
            pass
        time.sleep(0.5)
    return False


def _open_when_up(url: str, health: str, timeout: float = 60.0) -> None:
    if _wait_until_up(health, timeout):
        webbrowser.open(url)


def published_port(port: int) -> int:
    """The host port that reaches the container (compose passes RA_PUBLISHED_PORT); else the one served on."""
    value = (os.environ.get("RA_PUBLISHED_PORT") or "").strip()
    return int(value) if value.isdigit() and 0 < int(value) < 65536 else port


def container_lines(cfg: Config, port: int) -> list[str]:
    """What `serve` prints in the container once it answers: where to open it and what to do next."""
    from . import __version__

    host_port = published_port(port)
    base = cfg.public_url or f"http://localhost:{host_port}"
    mcp = cfg.public_url or f"http://127.0.0.1:{host_port}"
    lines = [
        f"Research Assist {__version__} is ready: open {base}",
        f"  MCP        {mcp}/mcp (setup for each agent: docs/MCP.md)",
        f"  Harness    {_claude_line(docker=True)}",
    ]
    if cfg.auth_mode == "token":
        lines.append("  Sign in    `docker compose exec research-assist research-assist token` prints the sign-in link")
    return lines


def _announce_when_up(cfg: Config, port: int) -> None:
    if not _wait_until_up(f"http://127.0.0.1:{port}/api/health", timeout=300):
        return
    try:
        lines = container_lines(cfg, port)
    except Exception as e:  # noqa: BLE001 - only a message
        lines = [f"Research Assist is ready (could not check the agent harness: {e})"]
    _say()
    for line in lines:
        _say(line)
    _say()


def announce_in_container(cfg: Config, port: int) -> None:
    """Print container_lines() once the server answers (in the background; returns at once)."""
    threading.Thread(target=_announce_when_up, args=(cfg, port), name="announce", daemon=True).start()


def up(cfg: Config, *, host: str, port: int, open_browser: bool, build: bool) -> int:
    from . import __version__
    from .__main__ import browser_host, sign_in_url
    from .config import ConfigError

    try:
        cfg.check_bind(host, port)
    except ConfigError as e:
        _say(f"research-assist: {e}")
        return 2
    if not port_free(host, port):
        _say(f"research-assist: port {port} on {host} is in use (is Research Assist already running?). "
             "Pick another one with --port.")
        return 1
    if not ensure_frontend(cfg, build=build):
        _say("research-assist: no web app to serve; the API still runs under /api.")

    base = cfg.public_url or f"http://{browser_host(host)}:{port}"
    url = sign_in_url(host, port) if cfg.auth_mode == "token" else base
    _say()
    _say(f"Research Assist {__version__}")
    _say(f"  Web app    {base}")
    _say(f"  MCP        {cfg.public_url or direct_url(host, port)}/mcp (setup for each agent: docs/MCP.md)")
    _say(f"  Data       {cfg.data_dir}")
    for name, line in _tool_lines(cfg):
        _say(f"  {name:<10} {line}")
    if cfg.auth_mode == "token":
        _say(f"  Sign in    {url}")
    _say("  Stop with Ctrl+C.")
    _say()

    if open_browser:
        health = f"{direct_url(host, port)}/api/health"
        threading.Thread(target=_open_when_up, args=(url, health), daemon=True).start()

    import uvicorn

    from .app import create_app

    uvicorn.run(create_app(), host=host, port=port, proxy_headers=False, log_level="info")
    return 0
