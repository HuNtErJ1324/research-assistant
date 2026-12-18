"""Process configuration (environment) and the secrets file.

Runtime, user-editable settings (brief time, models, ...) live in the database instead: see
``db.get_settings`` / ``models.AppSettings``.

Environment variables (all optional; a ``.env`` file at the repo root is loaded first):

  RA_DATA_DIR          where the database, secrets and caches live      (default: <repo>/data)
  RA_HOST / RA_PORT    bind address                                     (default: 127.0.0.1 / 8484)
  RA_AUTH              who may use the server (auth.py, docs/ARCHITECTURE.md "Auth"):
                         local      requests from this machine only (default)
                         token      anyone with the access token (RA_TOKEN, else one generated into the
                                    secrets file; `research-assist token` prints it)
                         tailscale  behind `tailscale serve`: this node's owner + Settings → allowed logins
                         none       no check; only for a loopback bind or a container (RA_IN_CONTAINER=1)
                                    whose port is published on 127.0.0.1
  RA_TOKEN             access token for RA_AUTH=token                   (default: generated)
  RA_IN_CONTAINER=1    running in the Docker image (allows RA_AUTH=none on 0.0.0.0)
  RA_PUBLISHED_PORT    the host port compose publishes; only for the address printed at startup (launcher.py)
  RA_DEMO=0            don't seed the sample library into an empty database on startup
  RA_MODELS_DIR        embedding model cache                            (default: <data dir>/models)
  RA_CLAUDE_BIN        agent harness CLI (Claude Code) for alphaXiv + AI features (default: `claude` on PATH)
  RA_GH_BIN            gh CLI used for the "use this server's gh login" GitHub mode (default: `gh` on PATH)
  RA_TAILSCALE_BIN     tailscale CLI, asked for this node's tailnet name/owner (default: `tailscale` on PATH)
  RA_GITHUB_CLIENT_ID  GitHub OAuth app client id; enables "Sign in with GitHub" (device flow)
  RA_FRONTEND_DIST     built frontend to serve                          (default: <repo>/frontend/dist)
  RA_PUBLIC_URL        external URL, used for links in the Atom feed    (e.g. https://research.example.com)
  RA_TIMEZONE / TZ     default timezone for "today" and the brief schedule (default: this machine's zone,
                       else UTC; until one is set here or in Settings, the web app adopts the browser's)
  RA_DEV_NO_AUTH=1     skip the identity check whatever RA_AUTH says (tests / local dev only)
  RA_DISABLE_SCHEDULER=1  don't start background schedules (tests)
  RA_EMBED_THREADS     CPU threads for the embedding model              (default: 1; see embeddings.py)
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import warnings
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv() -> None:
    env_file = REPO_ROOT / ".env"
    if not env_file.exists():
        return
    try:
        from dotenv import load_dotenv

        load_dotenv(env_file, override=False)
    except ImportError:  # pragma: no cover - python-dotenv is a declared dependency
        pass


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _known_zone(name: str | None) -> bool:
    if not name:
        return False
    try:
        ZoneInfo(name)
    except Exception:  # noqa: BLE001 - ZoneInfoNotFoundError, ValueError for paths, ...
        return False
    return True


def _system_timezone() -> str | None:
    """This machine's IANA zone name (/etc/localtime, the Windows registry, ...), or None."""
    try:
        from tzlocal import get_localzone_name

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            name = get_localzone_name()
    except Exception:  # noqa: BLE001 - no or conflicting zone configuration
        return None
    return name if _known_zone(name) else None


def _default_timezone() -> tuple[str, str]:
    """(zone, where it came from): RA_TIMEZONE, else TZ, else the system zone, else UTC."""
    for var in ("RA_TIMEZONE", "TZ"):
        value = (os.environ.get(var) or "").strip().removeprefix(":")
        if not value:
            continue
        if _known_zone(value):
            return value, var
        log.warning("ignoring %s=%r: not a known IANA timezone (e.g. Europe/Berlin)", var, value)
    system = _system_timezone()
    return (system, "system") if system else ("UTC", "default")


AUTH_MODES = ("local", "token", "tailscale", "none")
LOOPBACK_BINDS = frozenset({"127.0.0.1", "localhost", "::1"})


class ConfigError(ValueError):
    """The environment asks for something this server refuses to do (message says what to change)."""


def _auth_mode() -> str:
    mode = (os.environ.get("RA_AUTH") or "local").strip().lower()
    if mode not in AUTH_MODES:
        raise ConfigError(f"RA_AUTH={mode!r} is not one of {', '.join(AUTH_MODES)}")
    return mode


def is_loopback_bind(host: str) -> bool:
    h = host.strip().strip("[]").lower()
    return h in LOOPBACK_BINDS or h.startswith("127.")


@dataclass(frozen=True)
class Config:
    data_dir: Path
    host: str
    port: int
    claude_bin: str
    gh_bin: str | None
    tailscale_bin: str
    github_client_id: str | None
    frontend_dist: Path
    public_url: str | None
    timezone: str
    timezone_source: str          # "RA_TIMEZONE", "TZ", "system" (detected) or "default" (UTC)
    dev_no_auth: bool
    disable_scheduler: bool
    auth_mode: str = "local"      # AUTH_MODES
    access_token: str | None = None   # RA_TOKEN (RA_AUTH=token); None: generated (auth.access_token())
    in_container: bool = False
    demo_autoseed: bool = True
    models_dir_override: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "research-assist.db"

    @property
    def secrets_path(self) -> Path:
        return self.data_dir / "secrets.json"

    @property
    def claude_workdir(self) -> Path:
        """Empty working directory for headless agent runs (no CLAUDE.md, no project files)."""
        return self.data_dir / "claude-workdir"

    @property
    def models_dir(self) -> Path:
        """Cache for the local embedding model (RA_MODELS_DIR, e.g. baked into the Docker image)."""
        return self.models_dir_override or self.data_dir / "models"

    def check_bind(self, host: str, port: int | None = None) -> None:
        """Refuse RA_AUTH=none unless the bind is loopback or this runs in the container (ConfigError)."""
        if self.auth_mode == "none" and not self.dev_no_auth and not is_loopback_bind(host) \
                and not self.in_container:
            raise ConfigError(
                f"RA_AUTH=none would open the server to anyone who can reach {host}:{port or self.port}. Bind it to "
                "127.0.0.1, or use RA_AUTH=token (an access token) or RA_AUTH=tailscale instead."
            )


def load_config() -> Config:
    _load_dotenv()
    data_dir = Path(os.environ.get("RA_DATA_DIR") or (REPO_ROOT / "data")).expanduser().resolve()
    claude_bin = os.environ.get("RA_CLAUDE_BIN") or shutil.which("claude") or "claude"
    gh_bin = os.environ.get("RA_GH_BIN") or shutil.which("gh")
    timezone, timezone_source = _default_timezone()
    cfg = Config(
        data_dir=data_dir,
        host=os.environ.get("RA_HOST", "127.0.0.1"),
        port=int(os.environ.get("RA_PORT", "8484")),
        claude_bin=claude_bin,
        gh_bin=gh_bin,
        tailscale_bin=os.environ.get("RA_TAILSCALE_BIN") or shutil.which("tailscale") or "tailscale",
        github_client_id=os.environ.get("RA_GITHUB_CLIENT_ID") or None,
        frontend_dist=Path(os.environ.get("RA_FRONTEND_DIST") or (REPO_ROOT / "frontend" / "dist")),
        public_url=(os.environ.get("RA_PUBLIC_URL") or "").rstrip("/") or None,
        timezone=timezone,
        timezone_source=timezone_source,
        dev_no_auth=_flag("RA_DEV_NO_AUTH"),
        disable_scheduler=_flag("RA_DISABLE_SCHEDULER"),
        auth_mode=_auth_mode(),
        access_token=(os.environ.get("RA_TOKEN") or "").strip() or None,
        in_container=_flag("RA_IN_CONTAINER"),
        demo_autoseed=(os.environ.get("RA_DEMO") or "1").strip().lower() not in {"0", "false", "no", "off"},
        models_dir_override=Path(os.environ["RA_MODELS_DIR"]).expanduser() if os.environ.get("RA_MODELS_DIR") else None,
    )
    for d in (cfg.data_dir, cfg.claude_workdir, cfg.models_dir):
        d.mkdir(parents=True, exist_ok=True)
    return cfg


_config: Config | None = None
_config_lock = threading.Lock()


def get_config() -> Config:
    global _config
    with _config_lock:
        if _config is None:
            _config = load_config()
        return _config


def reset_config() -> None:
    """Forget the cached config so the next get_config() re-reads the environment (tests)."""
    global _config
    with _config_lock:
        _config = None


# ------------------------------------------------------------------------------------------------
# Secrets: a small JSON file with 0600 permissions (GitHub token etc). Never returned by the API.
# ------------------------------------------------------------------------------------------------
_secrets_lock = threading.Lock()


def read_secret(key: str) -> str | None:
    path = get_config().secrets_path
    with _secrets_lock:
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8")).get(key)
        except (OSError, ValueError):
            return None


def write_secret(key: str, value: str | None) -> None:
    """Set (or, with value=None, remove) a secret."""
    path = get_config().secrets_path
    with _secrets_lock:
        data: dict[str, str] = {}
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
