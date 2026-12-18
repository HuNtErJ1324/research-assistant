"""SQLite access: thread-local connections, migrations, small JSON/time helpers, settings.

Usage:
    from research_assist import db
    row = db.conn().execute("SELECT * FROM papers WHERE id = ?", (pid,)).fetchone()
    with db.transaction() as c:      # BEGIN IMMEDIATE ... COMMIT (ROLLBACK on exception)
        c.execute(...)

Connections are autocommit (isolation_level=None); group multi-statement writes in
db.transaction(). Each thread gets its own connection (FastAPI's threadpool and job threads).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .config import get_config
from .models import AppSettings, SettingsPatch

MIGRATIONS_DIR = Path(__file__).parent / "migrations"

_local = threading.local()
_init_lock = threading.Lock()
_initialized_for: set[str] = set()


def _connect(path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA busy_timeout=30000")
    c.execute("PRAGMA synchronous=NORMAL")
    return c


def conn() -> sqlite3.Connection:
    """This thread's connection to the configured database (migrated on first use)."""
    path = get_config().db_path
    key = str(path)
    cached = getattr(_local, "conns", None)
    if cached is None:
        cached = _local.conns = {}
    c = cached.get(key)
    if c is None:
        init_db()
        c = cached[key] = _connect(path)
    return c


def close_thread_connection() -> None:
    for c in getattr(_local, "conns", {}).values():
        try:
            c.close()
        except sqlite3.Error:
            pass
    _local.conns = {}


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    c = conn()
    if c.in_transaction:  # nested use joins the outer transaction
        yield c
        return
    c.execute("BEGIN IMMEDIATE")
    try:
        yield c
    except BaseException:
        c.execute("ROLLBACK")
        raise
    else:
        c.execute("COMMIT")


def _sql_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def init_db() -> None:
    """Create the database and apply pending migrations (idempotent, safe across threads)."""
    path = get_config().db_path
    key = str(path)
    with _init_lock:
        if key in _initialized_for:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        c = _connect(path)
        try:
            c.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            applied = {r[0] for r in c.execute("SELECT name FROM schema_migrations")}
            for f in sorted(MIGRATIONS_DIR.glob("*.sql")):
                if f.name in applied:
                    continue
                # Record the migration inside its own transaction, so a crash can't leave an applied
                # ALTER TABLE unrecorded (it would fail when re-run on the next start).
                record = "INSERT INTO schema_migrations(name, applied_at) VALUES ({}, {});".format(
                    _sql_quote(f.name), _sql_quote(now_iso())
                )
                c.executescript("BEGIN;\n" + f.read_text(encoding="utf-8") + "\n" + record + "\nCOMMIT;")
        finally:
            c.close()
        _initialized_for.add(key)


def reset_for_tests() -> None:
    close_thread_connection()
    with _init_lock:
        _initialized_for.clear()


# ------------------------------------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------------------------------------
def now_iso() -> str:
    """Current UTC time as ISO-8601 with a Z suffix, second precision."""
    return datetime.now(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def tz() -> ZoneInfo:
    try:
        return ZoneInfo(get_settings().timezone)
    except Exception:
        return ZoneInfo(get_config().timezone)


def today_local() -> date:
    return datetime.now(tz()).date()


def dumps(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def loads(s: str | None, default: Any = None) -> Any:
    if s is None or s == "":
        return default
    try:
        return json.loads(s)
    except ValueError:
        return default


def row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


# ------------------------------------------------------------------------------------------------
# Settings
# ------------------------------------------------------------------------------------------------
_settings_lock = threading.Lock()


def get_settings() -> AppSettings:
    rows = conn().execute("SELECT key, value FROM settings").fetchall()
    stored = {r["key"]: loads(r["value"]) for r in rows}
    defaults = AppSettings(timezone=get_config().timezone).model_dump()
    merged = {**defaults, **{k: v for k, v in stored.items() if k in defaults}}
    try:
        return AppSettings(**merged)
    except Exception:
        return AppSettings(**defaults)


def timezone_is_automatic() -> bool:
    """True while nobody chose a timezone: none saved in Settings, none set with RA_TIMEZONE or TZ."""
    if get_config().timezone_source not in ("system", "default"):
        return False
    return conn().execute("SELECT 1 FROM settings WHERE key = 'timezone'").fetchone() is None


def update_settings(patch: SettingsPatch | dict[str, Any]) -> AppSettings:
    data = patch.model_dump(exclude_none=True) if isinstance(patch, SettingsPatch) else dict(patch)
    allowed = set(AppSettings.model_fields)
    with _settings_lock, transaction() as c:
        for k, v in data.items():
            if k in allowed:
                c.execute(
                    "INSERT INTO settings(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (k, dumps(v)),
                )
    return get_settings()


def get_kv(key: str, default: Any = None) -> Any:
    """Internal key/value state (not user settings) — stored in the settings table under 'state:'."""
    row = conn().execute("SELECT value FROM settings WHERE key = ?", (f"state:{key}",)).fetchone()
    return loads(row["value"], default) if row else default


def set_kv(key: str, value: Any) -> None:
    conn().execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (f"state:{key}", dumps(value)),
    )
