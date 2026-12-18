"""jobs.py dispatcher and cross-process lock: per-kind queues that hold no worker, follow-up runs for
submits during a run, run_now, and the `job` CLI command's exclusive lock against the server's jobs."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from research_assist import __main__ as cli
from research_assist import config, jobs

WAIT_S = 10
# The lock between the server and the `job` command uses flock; without it (Windows) jobs simply don't wait.
needs_flock = pytest.mark.skipif(jobs.fcntl is None, reason="the cross-process job lock needs flock (POSIX)")


@pytest.fixture
def threaded(monkeypatch):
    """Run jobs on the real worker pool (not inline) and shut the pool down afterwards."""
    monkeypatch.setattr(jobs, "INLINE", False)
    yield
    jobs.shutdown()


@pytest.fixture
def register(monkeypatch) -> Callable[[str, Callable[[jobs.JobContext], Any]], None]:
    def add(kind: str, fn: Callable[[jobs.JobContext], Any]) -> None:
        monkeypatch.setitem(jobs._registry, kind, jobs.JobSpec(kind, fn, "test"))

    return add


def wait_for(cond: Callable[[], bool], timeout: float = WAIT_S) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.01)


def status(job_id: int) -> str:
    return (jobs.get_job(job_id) or {}).get("status", "?")


# ------------------------------------------------------------------------------------------------
# A burst of one kind never holds the pool
# ------------------------------------------------------------------------------------------------
def test_queued_same_kind_jobs_do_not_hold_workers(threaded, register):
    release = threading.Event()
    running = {"now": 0, "max": 0}
    lock = threading.Lock()

    def slow(ctx):
        with lock:
            running["now"] += 1
            running["max"] = max(running["max"], running["now"])
        release.wait(WAIT_S)
        with lock:
            running["now"] -= 1

    register("t_ask", slow)
    register("t_brief", lambda ctx: {"ok": True})
    asks = [jobs.submit("t_ask", {"q": i}, dedupe=False) for i in range(6)]   # more than the 4 workers
    wait_for(lambda: status(asks[0]) == "running")
    brief = jobs.submit("t_brief", trigger="schedule")
    wait_for(lambda: status(brief) == "succeeded")      # started while the asks are still blocked
    assert [status(a) for a in asks] == ["running"] + ["queued"] * 5
    release.set()
    wait_for(lambda: all(status(a) == "succeeded" for a in asks))
    assert running["max"] == 1
    started = [jobs.get_job(a)["started_at"] for a in asks]
    assert started == sorted(started)                    # FIFO within the kind


# ------------------------------------------------------------------------------------------------
# Dedupe: a queued job absorbs repeats; a running one gets exactly one follow-up run
# ------------------------------------------------------------------------------------------------
def test_submit_during_a_run_queues_one_follow_up(threaded, register):
    data = {"version": 1}
    seen: list[int] = []
    first_running = threading.Event()
    release = threading.Event()

    def embed(ctx):
        seen.append(data["version"])        # the worklist is chosen at start
        if len(seen) == 1:
            first_running.set()
            release.wait(WAIT_S)

    register("t_embed", embed)
    first = jobs.submit("t_embed")
    assert first_running.wait(WAIT_S)
    data["version"] = 2                     # e.g. enrich just refreshed abstracts...
    follow = jobs.submit("t_embed", trigger="chain")  # ...and chains embed while embed runs
    assert follow != first and status(follow) == "queued"
    assert jobs.submit("t_embed", trigger="chain") == follow     # repeats coalesce
    assert jobs.submit("t_embed", trigger="schedule") == follow
    release.set()
    wait_for(lambda: status(follow) == "succeeded")
    assert seen == [1, 2] and status(first) == "succeeded"
    assert len(jobs.list_jobs(kind="t_embed")) == 2


def test_inline_follow_up_runs_after_the_current_job(register):
    seen: list[int] = []

    def job(ctx):
        seen.append(ctx.job_id)
        if len(seen) == 1:
            again = ctx.chain("t_self")
            assert ctx.chain("t_self") == again              # coalesced
            assert jobs.get_job(again)["status"] == "queued"  # not run inside this one

    register("t_self", job)
    first = jobs.submit("t_self")
    assert len(seen) == 2 and seen[0] == first
    assert all(j["status"] == "succeeded" for j in jobs.list_jobs(kind="t_self"))


def test_dedupe_ignores_stale_rows_from_another_process(register):
    """A 'queued' row this process never queued (a killed CLI run, say) must not swallow a submit."""
    ran: list[int] = []
    register("t_stale", lambda ctx: ran.append(ctx.job_id))
    from research_assist import db

    stale = db.conn().execute(
        "INSERT INTO jobs(kind, status, trigger, args, created_at) VALUES ('t_stale', 'queued', 'manual', '{}', ?)",
        (db.now_iso(),),
    ).lastrowid
    jid = jobs.submit("t_stale")
    assert jid != stale and ran == [jid]


# ------------------------------------------------------------------------------------------------
# run_now
# ------------------------------------------------------------------------------------------------
def test_run_now_waits_for_a_running_job_of_its_kind(threaded, register):
    order: list[str] = []
    started = threading.Event()
    release = threading.Event()

    def sync(ctx):
        order.append(f"start {ctx.args.get('who')}")
        if ctx.args.get("who") == "pool":
            started.set()
            release.wait(WAIT_S)
        order.append(f"end {ctx.args.get('who')}")

    register("t_sync", sync)
    jobs.submit("t_sync", {"who": "pool"})
    assert started.wait(WAIT_S)
    result: dict[str, Any] = {}
    t = threading.Thread(target=lambda: result.update(jobs.run_now("t_sync", {"who": "now"})))
    t.start()
    time.sleep(0.2)
    assert order == ["start pool"]
    release.set()
    t.join(WAIT_S)
    assert result["status"] == "succeeded"
    assert order == ["start pool", "end pool", "start now", "end now"]


def test_handed_off_kind_is_not_owned_by_the_freed_worker(threaded, register, monkeypatch):
    """A worker that hands its kind to the next queued job is free for other work; if that work is a
    job calling run_now(kind) (the brief runs alphaxiv_sync first), it must wait, not fail as re-entrant."""
    release = threading.Event()
    owners: list[Any] = []
    real_start = jobs._start

    def spy(kind, job_id, epoch):
        with jobs._dispatch:
            owners.append(jobs._busy.get(kind, "free"))
        real_start(kind, job_id, epoch)

    monkeypatch.setattr(jobs, "_start", spy)
    register("t_hand", lambda ctx: release.wait(WAIT_S))
    first = jobs.submit("t_hand", {"n": 1})
    second = jobs.submit("t_hand", {"n": 2})
    release.set()
    wait_for(lambda: status(second) == "succeeded")
    assert status(first) == "succeeded"
    assert owners == [None, None]   # first dispatch, then the hand-off: no thread owns the kind yet


def test_run_now_of_its_own_kind_fails_instead_of_deadlocking(register):
    inner: dict[str, Any] = {}
    register("t_reent", lambda ctx: inner.update(jobs.run_now("t_reent")) if not inner else None)
    jobs.run_now("t_reent")
    assert inner["status"] == "failed" and "inside" in inner["error"]


# ------------------------------------------------------------------------------------------------
# Cross-process lock (server jobs vs. the `job` CLI command)
# ------------------------------------------------------------------------------------------------
_HOLD_EX = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
print("locked", flush=True)
sys.stdin.readline()
"""

_TAKE_EX = """
import sys
from research_assist import jobs
with jobs.exclusive_process(on_wait=lambda: print("waiting", flush=True)):
    print("exclusive", flush=True)
"""

_TRY_SH = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
try:
    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    print("free")
except BlockingIOError:
    print("held")
"""


def lock_path() -> str:
    return str(config.get_config().data_dir / jobs.LOCK_FILE)


@needs_flock
def test_server_jobs_wait_while_a_cli_job_runs(threaded, register):
    ran = threading.Event()
    register("t_push", lambda ctx: ran.set())
    cli_proc = subprocess.Popen([sys.executable, "-c", _HOLD_EX, lock_path()],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert cli_proc.stdout.readline().strip() == "locked"
        jid = jobs.submit("t_push", trigger="chain")
        wait_for(lambda: (jobs.get_job(jid) or {}).get("progress") == jobs.WAITING_FOR_CLI)
        assert status(jid) == "queued" and not ran.is_set()
    finally:
        cli_proc.stdin.write("\n")
        cli_proc.stdin.close()
        cli_proc.wait(WAIT_S)
    wait_for(lambda: status(jid) == "succeeded")
    assert jobs.get_job(jid)["progress"] is None  # the wait text does not outlive the wait


@needs_flock
def test_cli_waits_for_the_server_jobs_running_job(threaded, register):
    started = threading.Event()
    release = threading.Event()

    def outbox(ctx):
        started.set()
        release.wait(WAIT_S)

    register("t_outbox", outbox)
    jid = jobs.submit("t_outbox")
    assert started.wait(WAIT_S)
    proc = subprocess.Popen([sys.executable, "-c", _TAKE_EX], stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "waiting"
        time.sleep(0.2)
        assert proc.poll() is None                   # still blocked behind the running job
    finally:
        release.set()
    assert proc.stdout.readline().strip() == "exclusive"
    proc.wait(WAIT_S)
    wait_for(lambda: status(jid) == "succeeded")


@needs_flock
def test_cli_job_command_holds_the_lock_and_runs_chains(register, capsys):
    seen: list[str] = []

    def main_job(ctx):
        probe = subprocess.run([sys.executable, "-c", _TRY_SH, lock_path()], capture_output=True, text=True, check=False)
        seen.append(probe.stdout.strip())
        ctx.chain("t_cli_chain")
        return {"ok": True}

    register("t_cli", main_job)
    register("t_cli_chain", lambda ctx: seen.append("chained"))
    assert cli.main(["job", "t_cli"]) == 0
    assert seen == ["held", "chained"]                # exclusive during the run; the chain ran here
    assert jobs._exclusive_fd is None
    probe = subprocess.run([sys.executable, "-c", _TRY_SH, lock_path()], capture_output=True, text=True, check=False)
    assert probe.stdout.strip() == "free"
    assert '"status": "succeeded"' in capsys.readouterr().out
