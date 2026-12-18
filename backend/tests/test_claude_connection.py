"""Without a usable agent harness the app stays quiet: claude_cli.connection_state (missing / signed out /
no alphaXiv connector / ready), the scheduler waiting instead of piling up failed alphaXiv jobs, alphaXiv
calls and pushes that don't start an agent run while the harness can't run, syncing as soon as the harness
is signed in, and Settings → Connections → Agent harness (GET /api/status "claude", POST /api/claude/check)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from fake_cli import write_fake_cli

from research_assist import alphaxiv, claude_cli, config, db, jobs, papers, scheduler
from research_assist.claude_cli import ClaudeRun, ToolCall


@pytest.fixture(autouse=True)
def fresh_auth_cache():
    claude_cli.reset_auth_cache()
    yield
    claude_cli.reset_auth_cache()


@pytest.fixture
def signed_in(monkeypatch):
    """Set what `claude auth status` answers (True, False or None = can't tell)."""
    state = {"answer": True, "calls": 0}

    def probe(claude):
        state["calls"] += 1
        return state["answer"]

    monkeypatch.setattr(claude_cli, "_probe_auth_status", probe)
    return state


@pytest.fixture
def submitted(monkeypatch):
    from research_assist import app as app_module

    app_module._register_job_modules()
    kinds: list[str] = []
    monkeypatch.setattr(jobs, "submit", lambda kind, *a, **k: kinds.append(kind) or len(kinds))
    return kinds


def _tick_at(monkeypatch, now: datetime) -> None:
    monkeypatch.setattr(db, "now_iso", lambda: now.isoformat())
    monkeypatch.setattr(scheduler, "_started_at", now - timedelta(hours=1))
    scheduler.tick(now)


# ------------------------------------------------------------------------------------------------
# connection_state
# ------------------------------------------------------------------------------------------------
def test_missing_cli(monkeypatch, tmp_path, signed_in):
    monkeypatch.setenv("RA_CLAUDE_BIN", str(tmp_path / "no-such-claude"))
    config.reset_config()
    state, detail = claude_cli.connection_state()
    assert state == "missing" and "RA_CLAUDE_BIN" in detail
    assert not claude_cli.can_run() and signed_in["calls"] == 0


def test_signed_out_then_in(signed_in):
    signed_in["answer"] = False
    assert claude_cli.connection_state()[0] == "signed_out" and not claude_cli.can_run()
    signed_in["answer"] = True
    assert claude_cli.connection_state()[0] == "signed_out"          # cached for a little while ...
    assert claude_cli.connection_state(refresh=True)[0] == "ready"   # ... unless asked again


def test_unknown_auth_status_counts_as_ready(signed_in):
    """An older CLI without `claude auth status`: behave as before (try, and learn from the run)."""
    signed_in["answer"] = None
    assert claude_cli.connection_state() == ("ready", None)


def test_signed_in_answer_is_cached(signed_in):
    for _ in range(5):
        claude_cli.connection_state()
    assert signed_in["calls"] == 1


def test_connector_problem_recorded_and_cleared(signed_in, fake_claude):
    fake_claude.queue(ClaudeRun(ok=True, mcp_status={"claude.ai alphaXiv": "failed"}))
    with pytest.raises(alphaxiv.AlphaxivUnavailable):
        alphaxiv.call_tool("list_library", {"include_papers": True})
    state, detail = claude_cli.connection_state()
    assert state == "no_connector" and "Connectors" in detail and "docker compose exec" in detail
    fake_claude.queue(ClaudeRun(ok=True, tool_calls=[ToolCall(
        id="t1", name=claude_cli.alphaxiv_tool("list_library"), input={"include_papers": True},
        result_text='{"folders": []}')]))
    alphaxiv.call_tool("list_library", {"include_papers": True})
    assert claude_cli.connection_state() == ("ready", None)


def test_probe_reads_auth_status_json(monkeypatch, tmp_path):
    """The real probe against a stand-in CLI that prints what `claude auth status` prints."""
    out = '{"loggedIn": false, "authMethod": "none"}'
    fake = write_fake_cli(tmp_path / "bin", "claude", f"print({out!r}); sys.exit(1)")
    monkeypatch.setenv("RA_CLAUDE_BIN", str(fake))
    monkeypatch.setenv("RA_ALLOW_CLAUDE_IN_TESTS", "1")
    config.reset_config()
    assert claude_cli.auth_status() is False
    old = write_fake_cli(tmp_path / "old", "claude", "print('error: unknown command auth'); sys.exit(1)")
    monkeypatch.setenv("RA_CLAUDE_BIN", str(old))
    config.reset_config()
    assert claude_cli.auth_status() is None


def test_a_signed_out_answer_reads_as_an_error():
    """`claude -p` signed out ends with subtype "success", is_error and "Not logged in" as the result."""
    run = claude_cli.parse_stream([
        '{"type":"result","subtype":"success","is_error":true,"result":"Not logged in · Please run /login"}'])
    assert not run.ok and run.error == "the harness reported an error: Not logged in · Please run /login"


# ------------------------------------------------------------------------------------------------
# alphaXiv calls and pushes wait for a usable claude
# ------------------------------------------------------------------------------------------------
def _without_claude(monkeypatch, tmp_path, signed_in, answer) -> None:
    if answer == "missing":
        monkeypatch.setenv("RA_CLAUDE_BIN", str(tmp_path / "no-such-claude"))
        config.reset_config()
    else:
        signed_in["answer"] = answer


@pytest.mark.parametrize("answer", ["missing", False])
def test_discover_says_what_to_do_without_starting_claude(client, monkeypatch, tmp_path, signed_in, fake_claude,
                                                          answer):
    _without_claude(monkeypatch, tmp_path, signed_in, answer)
    feed = client.get("/api/discover/feed", params={"kind": "for_you", "limit": 30})
    search = client.post("/api/discover", json={"question": "fewer sampling steps"})
    for r in (feed, search):
        assert r.status_code == 503
        detail = r.json()["detail"]
        assert ("isn't signed in" in detail and "docker compose exec -it research-assist claude" in detail
                if answer is False else "isn't installed" in detail and "RA_CLAUDE_BIN" in detail)
    assert fake_claude.calls == []
    assert claude_cli.alphaxiv_problem() is None        # not mistaken for a missing connector


@pytest.mark.parametrize("answer", ["missing", False])
def test_claude_only_actions_are_refused_without_starting_a_job(client, monkeypatch, tmp_path, signed_in, fake_claude,
                                                               answer):
    """Ask this paper, Sync now, Suggest updates, ...: 503 with what to do, and no job left to fail."""
    from research_assist.routes import system

    _without_claude(monkeypatch, tmp_path, signed_in, answer)
    papers.upsert_paper({"arxiv_id": "1706.03762", "title": "Attention Is All You Need", "source": "manual"},
                        origin="ui", status="to_read")
    how = "docker compose exec -it research-assist claude" if answer is False else "RA_CLAUDE_BIN"
    r = client.post("/api/papers/1706.03762/ask", json={"question": "Which attention do they use?"})
    assert r.status_code == 503 and how in r.json()["detail"]
    assert db.conn().execute("SELECT count(*) FROM paper_qa").fetchone()[0] == 0   # no question left "running"
    assert set(system.NEEDS_CLAUDE) == {"alphaxiv_sync", "alphaxiv_outbox", "alphaxiv_notes_sync", "interests_seed",
                                        "interests_suggest"}
    for kind, what in system.NEEDS_CLAUDE.items():
        r = client.post(f"/api/jobs/{kind}")
        assert r.status_code == 503, kind
        assert r.json()["detail"].startswith(f"{what} runs through the agent harness") and how in r.json()["detail"]
    assert jobs.list_jobs() == [] and fake_claude.calls == []
    assert claude_cli.unavailable_reason("Anything") is not None


def test_ask_paper_tool_refused_without_claude(monkeypatch, tmp_path, signed_in, fake_claude):
    import asyncio

    from mcp import Client

    from research_assist import mcp_server

    async def ask() -> Any:
        async with Client(mcp_server.build_server()) as c:
            return await c.call_tool("ask_paper", {"paper": "2401.00001", "question": "Which reward?"})

    _without_claude(monkeypatch, tmp_path, signed_in, False)
    result = asyncio.run(ask())
    assert result.is_error and "isn't signed in" in result.content[0].text
    assert papers.get_paper("2401.00001") is None               # no stub added for an unknown paper
    assert db.conn().execute("SELECT count(*) FROM paper_qa").fetchone()[0] == 0 and fake_claude.calls == []


def test_claude_ready_has_no_reason(signed_in):
    assert claude_cli.unavailable_reason("Suggesting interests") is None


@pytest.mark.parametrize("answer", ["missing", False, True])
def test_status_changes_push_only_when_claude_can_run(monkeypatch, tmp_path, signed_in, submitted, answer):
    _without_claude(monkeypatch, tmp_path, signed_in, answer)
    papers.upsert_paper({"arxiv_id": "1706.03762", "title": "Attention Is All You Need", "source": "manual"},
                        origin="ui", status="to_read")
    papers.set_status("1706.03762", "reading")
    pending = db.conn().execute("SELECT count(*) FROM alphaxiv_outbox WHERE status = 'pending'").fetchone()[0]
    assert pending == 1                                  # queued either way; the scheduler pushes it later
    assert submitted == (["alphaxiv_outbox"] if answer is True else [])


# ------------------------------------------------------------------------------------------------
# Scheduler
# ------------------------------------------------------------------------------------------------
def _queue_outbox() -> None:
    papers.upsert_paper({"arxiv_id": "1706.03762", "title": "Attention Is All You Need", "source": "manual"},
                        origin="ui", status="to_read")
    papers.enqueue_alphaxiv("1706.03762", "set_status", {"status": "reading"}, submit=False)


@pytest.mark.parametrize("answer", ["missing", False])
def test_no_alphaxiv_jobs_without_a_usable_claude(monkeypatch, tmp_path, signed_in, submitted, answer):
    if answer == "missing":
        monkeypatch.setenv("RA_CLAUDE_BIN", str(tmp_path / "no-such-claude"))
        config.reset_config()
    else:
        signed_in["answer"] = answer
    _queue_outbox()
    now = datetime.now(db.tz()).replace(hour=12, minute=0, second=0, microsecond=0)
    for hours in (0, 7, 14, 21):
        _tick_at(monkeypatch, now + timedelta(hours=hours))
    assert "alphaxiv_sync" not in submitted and "alphaxiv_outbox" not in submitted


def test_brief_only_when_it_can_be_written(monkeypatch, tmp_path, submitted):
    monkeypatch.setenv("RA_CLAUDE_BIN", str(tmp_path / "no-such-claude"))
    config.reset_config()
    db.update_settings({"brief_time": "07:00"})
    day = datetime.now(db.tz()).replace(hour=8, minute=0, second=0, microsecond=0)
    _tick_at(monkeypatch, day)
    assert "brief" not in submitted                      # no claude and nothing in the backlog
    papers.upsert_paper({"arxiv_id": "1706.03762", "title": "Attention Is All You Need", "source": "manual"},
                        origin="ui", status="to_read")
    _tick_at(monkeypatch, day + timedelta(days=1))
    assert "brief" in submitted                          # a backlog brief needs no claude


def test_connector_failure_backs_off_for_a_day(monkeypatch, signed_in, submitted):
    now = datetime.now(db.tz()).replace(hour=12, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(db, "now_iso", lambda: (now - timedelta(hours=1)).isoformat())
    claude_cli.note_alphaxiv_problem("alphaXiv connector unavailable")
    _tick_at(monkeypatch, now)
    _tick_at(monkeypatch, now + timedelta(hours=7))
    assert "alphaxiv_sync" not in submitted
    _tick_at(monkeypatch, now + timedelta(hours=24))
    assert submitted.count("alphaxiv_sync") == 1


def test_sync_right_after_signing_in(monkeypatch, signed_in, submitted):
    now = datetime.now(db.tz()).replace(hour=12, minute=0, second=0, microsecond=0)
    signed_in["answer"] = False
    _tick_at(monkeypatch, now)
    assert "alphaxiv_sync" not in submitted
    signed_in["answer"] = True
    claude_cli.reset_auth_cache()
    _tick_at(monkeypatch, now + timedelta(minutes=3))   # long before the next 6-hourly sync
    assert submitted.count("alphaxiv_sync") == 1


def test_fulltext_waits_for_pdftotext(monkeypatch, submitted):
    from research_assist import fulltext

    monkeypatch.setattr(fulltext, "pdftotext_available", lambda: False)
    now = datetime.now(db.tz()).replace(hour=3, minute=45, second=0, microsecond=0)
    _tick_at(monkeypatch, now)
    assert "fulltext" not in submitted


# ------------------------------------------------------------------------------------------------
# API
# ------------------------------------------------------------------------------------------------
def test_status_and_check(client, signed_in, monkeypatch):
    signed_in["answer"] = False
    assert client.get("/api/status").json()["claude"] == {
        "state": "signed_out", "detail": "the harness isn't signed in", "job_id": None}
    signed_in["answer"] = True
    r = client.post("/api/claude/check").json()
    assert r["state"] == "ready" and r["job_id"] is None
    claude_cli.note_alphaxiv_problem("alphaXiv connector unavailable")
    started: list[str] = []
    monkeypatch.setattr(jobs, "submit", lambda kind, *a, **k: started.append(kind) or 42)
    r = client.post("/api/claude/check").json()
    assert r["state"] == "no_connector" and r["job_id"] == 42 and started == ["alphaxiv_sync"]
