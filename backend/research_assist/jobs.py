"""Background jobs: a registry of job kinds, a per-kind dispatcher over a thread pool, and job rows in the
`jobs` table.

Register a kind at import time of its module:

    from research_assist import jobs

    @jobs.job("alphaxiv_sync", "Mirror the alphaXiv library into the local database")
    def run_sync(ctx: jobs.JobContext) -> dict:
        ctx.progress("listing library")
        ...
        ctx.chain("enrich")          # queue a follow-up job (deduplicated)
        return {"papers": 117}       # stored as the job's JSON result

Submit work with jobs.submit("alphaxiv_sync", trigger="manual") -> job id. With dedupe=True (default) a
job of the same kind and args that is queued in this process and has not started yet is reused instead
of adding another. A running job is never reused: it may have picked its worklist before the caller's
change, so a submit during a run queues exactly one follow-up run (later submits coalesce into it).

Jobs of the same kind never run concurrently. A kind's further jobs wait in a per-kind queue without
holding a worker thread, and the next one is dispatched when the running one ends, so a burst of one kind
(several "Ask this paper" questions, say) never keeps other kinds such as the brief from starting.

Jobs of different processes never overlap either: while it runs, every job holds a shared lock on
<data_dir>/jobs.lock, and the `job` CLI command holds that lock exclusively (exclusive_process()). A job
run by hand therefore waits for the server's running jobs and the server's new jobs wait for it; the
in-process locks (per kind, sync._lock, zotero._lock) cannot see another process.

Job functions run in worker threads: use db.conn() normally.

Tests: set jobs.INLINE = True to run submitted jobs synchronously in the caller's thread.
"""

from __future__ import annotations

import os
import threading
import traceback
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import db

try:
    import fcntl
except ImportError:  # pragma: no cover - not POSIX: no cross-process lock
    fcntl = None  # type: ignore[assignment]

INLINE = False  # tests: run jobs synchronously

JobFn = Callable[["JobContext"], Any]

LOCK_FILE = "jobs.lock"
WAITING_FOR_CLI = "waiting for a job started from the command line to finish"


@dataclass
class JobSpec:
    kind: str
    fn: JobFn
    description: str


_registry: dict[str, JobSpec] = {}
_kind_locks: dict[str, threading.Lock] = {}
_registry_lock = threading.Lock()
_executor: ThreadPoolExecutor | None = None
_MAX_LOG_CHARS = 20000

# Dispatcher state, guarded by _dispatch.
_dispatch = threading.Condition()
_busy: dict[str, int | None] = {}          # kind -> thread running its job (None until a worker starts it)
_waiting: dict[str, deque[int]] = {}       # kind -> queued job ids waiting for the running one to end
_unstarted: dict[tuple[str, str], int] = {}  # (kind, args JSON) -> queued job not started yet (dedupe)
_unstarted_key: dict[int, tuple[str, str]] = {}
_epoch = 0                                 # bumped by shutdown(); workers of an older epoch stop dispatching

_exclusive_fd: int | None = None           # set while this process holds jobs.lock exclusively (CLI)


def job(kind: str, description: str = "") -> Callable[[JobFn], JobFn]:
    def deco(fn: JobFn) -> JobFn:
        with _registry_lock:
            _registry[kind] = JobSpec(kind, fn, description)
            _kind_locks.setdefault(kind, threading.Lock())
        return fn

    return deco


def registered_kinds() -> dict[str, str]:
    return {k: s.description for k, s in _registry.items()}


class JobContext:
    def __init__(self, job_id: int, kind: str, args: dict[str, Any]):
        self.job_id = job_id
        self.kind = kind
        self.args = args

    def log(self, msg: str) -> None:
        line = f"[{db.now_iso()}] {msg}\n"
        c = db.conn()
        c.execute(
            "UPDATE jobs SET log = substr(log || ?, -?) WHERE id = ?", (line, _MAX_LOG_CHARS, self.job_id)
        )

    def progress(self, msg: str) -> None:
        """Set the one-line progress shown in the UI (also appended to the log)."""
        db.conn().execute("UPDATE jobs SET progress = ? WHERE id = ?", (msg, self.job_id))
        self.log(msg)

    def chain(self, kind: str, args: dict[str, Any] | None = None) -> int | None:
        """Queue a follow-up job; returns its id (None if that kind isn't registered)."""
        if kind not in _registry:
            self.log(f"chain: unknown job kind {kind!r}")
            return None
        return submit(kind, args or {}, trigger="chain")


def _get_executor() -> ThreadPoolExecutor:
    global _executor
    with _registry_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="job")
        return _executor


# ------------------------------------------------------------------------------------------------
# Cross-process lock (<data_dir>/jobs.lock): shared per running job, exclusive for the `job` CLI
# ------------------------------------------------------------------------------------------------
def _lock_path() -> Path:
    from .config import get_config

    path = get_config().data_dir / LOCK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def _process_lock(job_id: int) -> Iterator[None]:
    """Hold jobs.lock shared while a job runs (no-op in the process that holds it exclusively)."""
    if fcntl is None or _exclusive_fd is not None:
        yield
        return
    fd = os.open(_lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            db.conn().execute("UPDATE jobs SET progress = ? WHERE id = ?", (WAITING_FOR_CLI, job_id))
            fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)  # releases the lock


@contextmanager
def exclusive_process(on_wait: Callable[[], None] | None = None) -> Iterator[None]:
    """Hold jobs.lock exclusively while running jobs by hand (the `job` CLI command).

    Waits until no other process (the server) is running a job, calling on_wait() first if it has to
    wait; the other processes' jobs then wait until this block exits.
    """
    global _exclusive_fd
    if fcntl is None:
        yield
        return
    fd = os.open(_lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if on_wait is not None:
                on_wait()
            fcntl.flock(fd, fcntl.LOCK_EX)
        _exclusive_fd = fd
        yield
    finally:
        _exclusive_fd = None
        os.close(fd)


# ------------------------------------------------------------------------------------------------
# Dispatcher: one running job per kind; further jobs of a busy kind wait without a worker thread
# ------------------------------------------------------------------------------------------------
def _insert_job(kind: str, args_json: str, trigger: str) -> int:
    cur = db.conn().execute(
        "INSERT INTO jobs(kind, status, trigger, args, created_at) VALUES (?, 'queued', ?, ?, ?)",
        (kind, trigger, args_json, db.now_iso()),
    )
    return int(cur.lastrowid)


def submit(kind: str, args: dict[str, Any] | None = None, *, trigger: str = "manual", dedupe: bool = True) -> int:
    if kind not in _registry:
        raise KeyError(f"unknown job kind {kind!r}")
    args_json = db.dumps(args or {})
    key = (kind, args_json)
    if dedupe:
        with _dispatch:
            if key in _unstarted:
                return _unstarted[key]
    job_id = _insert_job(kind, args_json, trigger)  # never wait on the database while holding _dispatch
    duplicate_of: int | None = None
    start, epoch = False, -1
    with _dispatch:
        if dedupe and key in _unstarted:  # an identical submit got there first
            duplicate_of = _unstarted[key]
        else:
            if dedupe:
                _unstarted[key] = job_id
                _unstarted_key[job_id] = key
            if kind in _busy:
                _waiting.setdefault(kind, deque()).append(job_id)
            else:
                _busy[kind] = None
                start = True
            epoch = _epoch
    if duplicate_of is not None:
        db.conn().execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        return duplicate_of
    if start:
        _start(kind, job_id, epoch)
    return job_id


def _start(kind: str, job_id: int, epoch: int) -> None:
    """Run job_id, whose kind is already marked busy: inline, or as a new task for the worker pool."""
    if INLINE:
        _drain(kind, job_id, epoch)
        return
    try:
        _get_executor().submit(_drain, kind, job_id, epoch, True)
    except RuntimeError:  # pool shut down (server stopping): rows stay queued; recover_interrupted fails them
        while _release(kind, epoch) is not None:
            pass


def _drain(kind: str, job_id: int, epoch: int, worker: bool = False) -> None:
    """Run a kind's job, then hand the kind to its next queued job or free it.

    On a worker the next job becomes a new pool task (behind other kinds' jobs); inline it runs here.
    """
    nxt: int | None = job_id
    while nxt is not None:
        with _dispatch:
            if epoch == _epoch and kind in _busy:
                _busy[kind] = threading.get_ident()
        try:
            _run(nxt)
        finally:
            nxt = _release(kind, epoch)
            if nxt is not None and worker:
                _start(kind, nxt, epoch)
                nxt = None


def _release(kind: str, epoch: int) -> int | None:
    """The kind's job ended: returns its next queued job id (the kind stays busy), or frees the kind."""
    with _dispatch:
        if epoch != _epoch:
            return None
        queue = _waiting.get(kind)
        if queue:
            # Not this thread's any more: run_now on it (from its next pool task) must wait, not fail.
            _busy[kind] = None
            return queue.popleft()
        _waiting.pop(kind, None)
        _busy.pop(kind, None)
        _dispatch.notify_all()
        return None


def _mark_started(job_id: int) -> None:
    with _dispatch:
        key = _unstarted_key.pop(job_id, None)
        if key is not None and _unstarted.get(key) == job_id:
            del _unstarted[key]


def run_now(kind: str, args: dict[str, Any] | None = None, *, trigger: str = "manual") -> dict[str, Any]:
    """Run a job synchronously in this thread (CLI, or a job that needs another kind's result first).

    Waits while a job of the same kind runs. Returns the finished job row as a dict.
    """
    job_id = _insert_job(kind, db.dumps(args or {}), trigger)
    me = threading.get_ident()
    with _dispatch:
        reentrant = False
        while kind in _busy:
            if _busy[kind] == me:
                reentrant = True
                break
            _dispatch.wait()
        if not reentrant:
            _busy[kind] = me
        epoch = _epoch
    if reentrant:  # waiting for ourselves would never end
        _finish(job_id, "failed", error=f"run_now({kind!r}) called from inside a {kind!r} job")
        return get_job(job_id) or {}
    try:
        _run(job_id)
    finally:
        nxt = _release(kind, epoch)
        if nxt is not None:
            _start(kind, nxt, epoch)
    return get_job(job_id) or {}


def _run(job_id: int) -> None:
    try:
        row = db.conn().execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return
        spec = _registry.get(row["kind"])
        if spec is None:
            _finish(job_id, "failed", error=f"unknown job kind {row['kind']!r}")
            return
        # The dispatcher runs one job per kind at a time, so the kind lock never waits; it guards that.
        with _process_lock(job_id), _kind_locks.setdefault(spec.kind, threading.Lock()):
            _mark_started(job_id)  # from here on a submit queues a follow-up instead of reusing this job
            db.conn().execute(
                # Clears any WAITING_FOR_CLI left from waiting on the process lock.
                "UPDATE jobs SET status = 'running', started_at = ?, progress = NULL WHERE id = ?",
                (db.now_iso(), job_id),
            )
            ctx = JobContext(job_id, spec.kind, db.loads(row["args"], {}) or {})
            try:
                result = spec.fn(ctx)
            except Exception as e:  # noqa: BLE001 - every failure is recorded on the job
                tb = traceback.format_exc(limit=8)
                ctx.log(tb)
                _finish(job_id, "failed", error=f"{type(e).__name__}: {e}")
                return
            _finish(job_id, "succeeded", result=result)
    except Exception as e:  # noqa: BLE001
        try:
            _finish(job_id, "failed", error=f"job runner error: {e}")
        except Exception:
            pass
    finally:
        _mark_started(job_id)  # whatever happened, later submits must not reuse this job
        if not INLINE:
            db.close_thread_connection()


def _finish(job_id: int, status: str, *, result: Any = None, error: str | None = None) -> None:
    db.conn().execute(
        "UPDATE jobs SET status = ?, result = ?, error = ?, finished_at = ? WHERE id = ?",
        (status, db.dumps(result) if result is not None else None, error, db.now_iso(), job_id),
    )


def recover_interrupted() -> int:
    """Mark jobs left queued/running by a previous process as failed. Call once at startup."""
    cur = db.conn().execute(
        "UPDATE jobs SET status = 'failed', error = 'interrupted by server restart', finished_at = ? "
        "WHERE status IN ('queued','running')",
        (db.now_iso(),),
    )
    return cur.rowcount


def _row_to_job(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["args"] = db.loads(d.get("args"), {}) or {}
    d["result"] = db.loads(d.get("result"))
    return d


def get_job(job_id: int) -> dict[str, Any] | None:
    row = db.conn().execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return _row_to_job(row) if row else None


def list_jobs(limit: int = 50, kind: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
    q = "SELECT * FROM jobs"
    where, params = [], []
    if kind:
        where.append("kind = ?")
        params.append(kind)
    if status:
        where.append("status = ?")
        params.append(status)
    if where:
        q += " WHERE " + " AND ".join(where)
    q += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    return [_row_to_job(r) for r in db.conn().execute(q, params).fetchall()]


def last_job(kind: str, status: str | None = None) -> dict[str, Any] | None:
    rows = list_jobs(limit=1, kind=kind, status=status)
    return rows[0] if rows else None


def prune_jobs(keep_days: int = 30) -> int:
    cur = db.conn().execute(
        "DELETE FROM jobs WHERE status IN ('succeeded','failed') AND created_at < "
        "strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)",
        (f"-{int(keep_days)} days",),
    )
    return cur.rowcount


def shutdown() -> None:
    global _executor, _epoch
    with _registry_lock:
        ex, _executor = _executor, None
    with _dispatch:
        # Jobs still waiting stay 'queued' in the database (recover_interrupted fails them at startup).
        _epoch += 1
        _busy.clear()
        _waiting.clear()
        _unstarted.clear()
        _unstarted_key.clear()
        _dispatch.notify_all()
    if ex is not None:
        ex.shutdown(wait=False, cancel_futures=True)
