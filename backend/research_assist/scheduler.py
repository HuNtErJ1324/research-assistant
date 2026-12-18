"""Recurring work. A single background thread wakes every 30 s and submits due jobs.

Schedules (times in the user's timezone, from AppSettings):
  * brief            daily at brief_time                     (if brief_enabled, and the agent can run or the
                                                              backlog has papers for a fallback brief)
  * github_refresh   daily 40 minutes before brief_time      (if GitHub is connected)
  * alphaxiv_sync    every sync_interval_hours (first run ~1 min after startup), and at once when the
                     harness becomes signed in
  * alphaxiv_outbox  every 10 minutes while outbox items are pending (status changes also submit it directly)
  * zotero_sync      every sync_interval_hours while Zotero is connected (first run ~3 min after startup)
  * zotero_push      every 10 minutes while Zotero outbox items are pending (changes also submit it directly)
  * maintenance      daily at 04:15
  * fulltext         daily at 03:30: index PDFs of papers that have no full text yet (syncs also chain it),
                     if pdftotext is installed
  * sources_sync     every sync_interval_hours while a Google Drive / git source is enabled (~5 min after startup)

Without a usable agent harness the alphaXiv schedules wait instead of failing every few hours: they need
the harness installed and signed in (claude_cli.connection_state), and after a run found no working
alphaXiv connector they try again once a day (or when the user asks: Settings → Connections → Agent harness
→ Check again).

Last-fired times are kept in the settings table (state:sched:<name>) so a restart doesn't re-fire a
daily job that already ran today, and a job missed while the server was down runs once on startup
(catch-up) if its scheduled time today has already passed.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime, timedelta

from . import claude_cli, db, jobs

log = logging.getLogger(__name__)

_thread: threading.Thread | None = None
_stop = threading.Event()
TICK_SECONDS = 30


def _hhmm(s: str, minus_minutes: int = 0) -> tuple[int, int]:
    h, m = (int(x) for x in s.split(":"))
    t = (h * 60 + m - minus_minutes) % (24 * 60)
    return t // 60, t % 60


def _daily_due(name: str, hour: int, minute: int, now: datetime) -> bool:
    """Due if today's slot has passed and we haven't fired since that slot."""
    slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if now < slot:
        return False
    last = db.parse_iso(db.get_kv(f"sched:{name}"))
    return last is None or last < slot.astimezone(last.tzinfo)


def _interval_due(name: str, every: timedelta, now: datetime, first_delay: timedelta) -> bool:
    last = db.parse_iso(db.get_kv(f"sched:{name}"))
    if last is None:
        started = _started_at or now
        return now - started >= first_delay
    return now - last.astimezone(now.tzinfo) >= every


def _mark(name: str) -> None:
    db.set_kv(f"sched:{name}", db.now_iso())


def _github_connected() -> bool:
    # Avoid importing github.py at module import (it registers jobs); resolve lazily.
    try:
        from . import github  # noqa: WPS433

        return bool(github.is_connected())
    except Exception:
        return False


def _zotero_connected() -> bool:
    try:
        from . import zotero  # noqa: WPS433

        return bool(zotero.is_connected())
    except Exception:
        return False


def _sources_enabled() -> bool:
    return db.conn().execute("SELECT 1 FROM doc_sources WHERE enabled = 1 LIMIT 1").fetchone() is not None


def _pending_zotero() -> int:
    row = db.conn().execute("SELECT count(*) AS n FROM zotero_outbox WHERE status = 'pending'").fetchone()
    return int(row["n"])


def _pending_outbox() -> int:
    row = db.conn().execute("SELECT count(*) AS n FROM alphaxiv_outbox WHERE status = 'pending'").fetchone()
    return int(row["n"])


_started_at: datetime | None = None
CONNECTOR_RETRY = timedelta(hours=24)   # after a run found no working alphaXiv connector


def _alphaxiv_ready(now: datetime) -> bool:
    """Whether scheduled alphaXiv work should run: the harness installed and signed in, and no connector failure
    in the last CONNECTOR_RETRY (a failure older than that gets one more try)."""
    state, _ = claude_cli.connection_state()
    if state in ("missing", "signed_out"):
        return False
    problem = claude_cli.alphaxiv_problem()
    at = db.parse_iso(problem["at"]) if problem else None
    return at is None or now - at.astimezone(now.tzinfo) >= CONNECTOR_RETRY


def _brief_possible() -> bool:
    """An AI brief needs the agent harness; without it a fallback brief still needs papers in the backlog."""
    if claude_cli.can_run():
        return True
    return db.conn().execute(
        "SELECT 1 FROM papers WHERE status IN ('to_read', 'reading') LIMIT 1"
    ).fetchone() is not None


def _pdftotext_installed() -> bool:
    try:
        from . import fulltext  # noqa: WPS433

        return fulltext.pdftotext_available()
    except Exception:  # noqa: BLE001
        return False


def _claude_signed_in_now(now: datetime) -> None:
    """Sync alphaXiv as soon as the harness goes from missing / signed out to usable (e.g. right after `/login`
    in the container), instead of waiting for the next interval."""
    state, _ = claude_cli.connection_state()
    previous = db.get_kv("claude_state")
    if state != previous:
        db.set_kv("claude_state", state)
    if previous in ("missing", "signed_out") and state == "ready":
        log.info("the harness is signed in now; syncing alphaXiv")
        _submit("alphaxiv_sync", "alphaxiv_sync")


def _submit(name: str, kind: str, condition: Callable[[], bool] | None = None) -> None:
    if kind not in jobs.registered_kinds():
        return
    if condition is not None and not condition():
        _mark(name)
        return
    try:
        jobs.submit(kind, trigger="schedule")
    except Exception as e:  # noqa: BLE001
        log.warning("scheduler could not submit %s: %s", kind, e)
    _mark(name)


def tick(now: datetime | None = None) -> None:
    """One scheduling pass (exposed for tests)."""
    s = db.get_settings()
    now = now or datetime.now(db.tz())
    _claude_signed_in_now(now)
    if s.brief_enabled:
        bh, bm = _hhmm(s.brief_time)
        if _daily_due("brief", bh, bm, now):
            _submit("brief", "brief", _brief_possible)
        gh, gm = _hhmm(s.brief_time, minus_minutes=40)
        if _daily_due("github_refresh", gh, gm, now):
            _submit("github_refresh", "github_refresh", _github_connected)
    if _interval_due("alphaxiv_sync", timedelta(hours=s.sync_interval_hours), now, timedelta(minutes=1)):
        _submit("alphaxiv_sync", "alphaxiv_sync", lambda: _alphaxiv_ready(now))
    if _interval_due("alphaxiv_outbox", timedelta(minutes=10), now, timedelta(minutes=2)):
        _submit("alphaxiv_outbox", "alphaxiv_outbox", lambda: _pending_outbox() > 0 and _alphaxiv_ready(now))
    if _interval_due("zotero_sync", timedelta(hours=s.sync_interval_hours), now, timedelta(minutes=3)):
        _submit("zotero_sync", "zotero_sync", _zotero_connected)
    if _interval_due("zotero_push", timedelta(minutes=10), now, timedelta(minutes=4)):
        _submit("zotero_push", "zotero_push", lambda: _pending_zotero() > 0 and _zotero_connected())
    if _daily_due("maintenance", 4, 15, now):
        _submit("maintenance", "maintenance")
    if _daily_due("fulltext", 3, 30, now):
        _submit("fulltext", "fulltext", _pdftotext_installed)
    if _interval_due("sources_sync", timedelta(hours=s.sync_interval_hours), now, timedelta(minutes=5)):
        _submit("sources_sync", "sources_sync", _sources_enabled)


def next_brief_at() -> str | None:
    s = db.get_settings()
    if not s.brief_enabled:
        return None
    now = datetime.now(db.tz())
    h, m = _hhmm(s.brief_time)
    slot = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if now >= slot and not _daily_due("brief", h, m, now):
        slot += timedelta(days=1)  # today's already fired
    return slot.isoformat()


def _loop() -> None:
    while not _stop.is_set():
        try:
            tick()
        except Exception as e:  # noqa: BLE001
            log.exception("scheduler tick failed: %s", e)
        finally:
            db.close_thread_connection()
        _stop.wait(TICK_SECONDS)


def start() -> None:
    global _thread, _started_at
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    _started_at = datetime.now(db.tz())
    _thread = threading.Thread(target=_loop, name="scheduler", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
