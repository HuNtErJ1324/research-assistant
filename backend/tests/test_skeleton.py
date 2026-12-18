"""Tests for the shared skeleton: db, jobs, claude stream parsing, scheduler, system routes."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fake_cli import write_fake_cli
from synthetic_library import N_FOLDERS

from research_assist import claude_cli, config, db, jobs, scheduler

FIXTURES = Path(__file__).parent / "fixtures"


def test_migrations_create_tables():
    names = {r[0] for r in db.conn().execute("SELECT name FROM sqlite_master WHERE type IN ('table')")}
    for t in ("papers", "papers_fts", "embeddings", "folders", "briefs", "brief_items", "jobs", "interests",
              "github_projects", "alphaxiv_outbox", "paper_qa", "settings"):
        assert t in names


def test_fts_triggers_follow_updates():
    c = db.conn()
    now = db.now_iso()
    c.execute(
        "INSERT INTO papers(id, title, abstract, source, added_at, updated_at, status_changed_at) "
        "VALUES ('2501.12948', 'DeepSeek-R1', 'reasoning via reinforcement learning', 'manual', ?, ?, ?)",
        (now, now, now),
    )
    hit = c.execute("SELECT rowid FROM papers_fts WHERE papers_fts MATCH 'reinforcement'").fetchall()
    assert len(hit) == 1
    c.execute("UPDATE papers SET abstract = 'distillation' WHERE id = '2501.12948'")
    assert not c.execute("SELECT rowid FROM papers_fts WHERE papers_fts MATCH 'reinforcement'").fetchall()
    assert c.execute("SELECT rowid FROM papers_fts WHERE papers_fts MATCH 'distillation'").fetchall()


def test_settings_roundtrip():
    s = db.get_settings()
    assert s.brief_time == "07:00"
    s2 = db.update_settings({"brief_time": "06:30", "bogus": 1})
    assert s2.brief_time == "06:30"
    db.set_kv("x", {"a": 1})
    assert db.get_kv("x") == {"a": 1}
    assert db.get_settings().brief_time == "06:30"


@pytest.mark.parametrize("env,system,expected", [
    ({"RA_TIMEZONE": "Europe/Berlin", "TZ": "Asia/Tokyo"}, "America/Chicago", ("Europe/Berlin", "RA_TIMEZONE")),
    ({"TZ": ":Asia/Tokyo"}, "America/Chicago", ("Asia/Tokyo", "TZ")),
    ({"RA_TIMEZONE": "Mars/Olympus_Mons", "TZ": "PST8PDT-junk"}, "America/Chicago", ("America/Chicago", "system")),
    ({}, None, ("UTC", "default")),
])
def test_default_timezone(monkeypatch, env, system, expected):
    """RA_TIMEZONE, else TZ, else this machine's zone, else UTC; unknown names are skipped."""
    for name in ("RA_TIMEZONE", "TZ"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(config, "_system_timezone", lambda: system)
    assert config._default_timezone() == expected


def test_system_timezone_is_a_known_zone_or_none():
    zone = config._system_timezone()
    assert zone is None or config._known_zone(zone)


def test_timezone_is_automatic_until_one_is_chosen(client, monkeypatch):
    assert client.get("/api/status").json()["timezone_auto"] is False      # tests set RA_TIMEZONE
    monkeypatch.delenv("RA_TIMEZONE")
    monkeypatch.setattr(config, "_system_timezone", lambda: None)
    config.reset_config()
    st = client.get("/api/status").json()
    assert st["timezone_auto"] is True and st["timezone"] == "UTC"
    assert client.put("/api/settings", json={"timezone": "Europe/Berlin"}).status_code == 200
    st = client.get("/api/status").json()
    assert st["timezone_auto"] is False and st["timezone"] == "Europe/Berlin"


def test_parse_stream_library(stream_fixture):
    run = stream_fixture("stream_list_library.jsonl")
    assert run.ok
    calls = run.calls_named("list_library")
    assert len(calls) == 1
    import json

    data = json.loads(calls[0].result_text)
    assert any(f["type"] == "default-to-read" for f in data["folders"])


def test_parse_stream_multi(stream_fixture):
    run = stream_fixture("stream_multi_tools.jsonl")
    assert run.ok
    assert run.structured and len(run.structured["ids"]) == 3
    assert run.calls_named("discover_papers")[0].result_text.startswith("1. [ID=")
    assert "papers" in run.calls_named("get_for_you_feed")[0].result_text
    assert run.calls_named("get_paper_content")[0].result_text.startswith("## Research Report")
    assert claude_cli.alphaxiv_connected(run) in (True, None)


def _persisted_event(raw, *, key="tool_use_result", n_results=1) -> list[dict]:
    """A run whose single list_library result reached message.content only as a persisted preview."""
    name = claude_cli.alphaxiv_tool("list_library")
    preview = ("<persisted-output>\nOutput too large (99.0KB). Full output saved to: /x/tool-results/t1.json\n\n"
               'Preview (first 2KB):\n[\n  {\n    "type": "text",\n    "text": "{\\"folders\\":[...\n...\n'
               "</persisted-output>")
    results = [{"type": "tool_result", "tool_use_id": f"t{i}", "content": preview} for i in range(1, n_results + 1)]
    user: dict = {"type": "user", "message": {"role": "user", "content": results}}
    if raw is not None:
        user[key] = raw
    return [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": f"t{i}", "name": name, "input": {"include_papers": True}}
            for i in range(1, n_results + 1)]}},
        user,
        {"type": "result", "subtype": "success", "is_error": False, "result": "DONE"},
    ]


def test_parse_stream_persisted_output_uses_raw_result(stream_fixture):
    """Recorded-style stream: a ~80 KB get_paper_content result reached the model as a 2 KB preview."""
    lines = (FIXTURES / "stream_persisted_paper_content.jsonl").read_text().splitlines()
    user = next(json.loads(x) for x in lines if '"tool_use_result": [' in x)
    assert user["message"]["content"][0]["content"].startswith(claude_cli.PERSISTED_OUTPUT_TAG)
    run = stream_fixture("stream_persisted_paper_content.jsonl")
    assert run.ok
    text = run.calls_named("get_paper_content")[0].result_text
    assert text == user["tool_use_result"][0]["text"] and len(text) > 70_000
    assert text.startswith("Synthetic Paper:") and not claude_cli.is_persisted_preview(text)
    # The large library listing: the raw JSON parses although the preview was cut mid-string.
    lib = stream_fixture("stream_persisted_list_library.jsonl").calls_named("list_library")[0].result_text
    assert len(json.loads(lib)["folders"]) == N_FOLDERS + 1


@pytest.mark.parametrize("raw,key", [
    ('{"folders":[]}', "tool_use_result"),                                              # plain string
    ([{"type": "text", "text": '{"folders":'}, {"type": "text", "text": "[]}"}], "tool_use_result"),  # blocks
    ({"content": [{"type": "text", "text": '{"folders":[]}'}]}, "tool_use_result"),      # dict with blocks
    ({"content": '{"folders":[]}'}, "tool_use_result"),                                  # dict with a string
    ([{"type": "text", "text": '{"folders":[]}'}], "toolUseResult"),                     # transcript spelling
])
def test_parse_stream_persisted_output_shapes(raw, key):
    run = claude_cli.parse_stream(_persisted_event(raw, key=key))
    assert run.tool_calls[0].result_text == '{"folders":[]}'


@pytest.mark.parametrize("raw,n_results", [(None, 1), ({"stdout": "x"}, 1), ("{}", 2)])
def test_parse_stream_persisted_output_without_usable_raw_keeps_preview(raw, n_results):
    """No raw output, or one raw output for several results: the preview stays (callers reject it)."""
    run = claude_cli.parse_stream(_persisted_event(raw, n_results=n_results))
    assert all(claude_cli.is_persisted_preview(t.result_text) for t in run.tool_calls)
    assert not claude_cli.is_persisted_preview('{"folders": []}') and not claude_cli.is_persisted_preview(None)


# ------------------------------------------------------------------------------------------------
# run_claude against a fake CLI script (never the real claude)
# ------------------------------------------------------------------------------------------------
@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    """Point RA_CLAUDE_BIN at a fake CLI; returns a function that sets its (Python) body."""
    def set_body(body: str) -> Path:
        return write_fake_cli(tmp_path / "bin", "fake-claude", body)

    script = set_body("sys.exit(1)")
    monkeypatch.setenv("RA_CLAUDE_BIN", str(script))
    monkeypatch.setenv("RA_ALLOW_CLAUDE_IN_TESTS", "1")
    config.reset_config()
    yield set_body
    config.reset_config()


@pytest.fixture
def held_slots():
    """Take every claude slot (as if two long runs were in progress); released at the end."""
    held = []
    for _ in range(claude_cli._MAX_CONCURRENT):
        assert claude_cli._slots.acquire(timeout=5)
        held.append(1)

    def release_one() -> None:
        held.pop()
        claude_cli._slots.release()

    yield release_one
    while held:
        release_one()


def _all_slots_free() -> bool:
    got = 0
    while got < claude_cli._MAX_CONCURRENT and claude_cli._slots.acquire(timeout=0.5):
        got += 1
    for _ in range(got):
        claude_cli._slots.release()
    return got == claude_cli._MAX_CONCURRENT


def test_run_claude_reads_raw_output_of_persisted_result(fake_cli):
    fake_cli(f"sys.stdout.buffer.write(open({str(FIXTURES / 'stream_persisted_list_library.jsonl')!r}, 'rb').read())")
    run = claude_cli.run_claude("relay", timeout_s=30)
    assert run.ok and len(json.loads(run.calls_named("list_library")[0].result_text)["folders"]) == N_FOLDERS + 1
    assert _all_slots_free()


def test_run_claude_busy_when_no_slot_frees_up(fake_cli, held_slots, tmp_path):
    marker = tmp_path / "started"
    fake_cli(f"open({str(marker)!r}, 'w').close()")
    t0 = time.monotonic()
    with pytest.raises(claude_cli.ClaudeBusy, match="busy"):
        claude_cli.run_claude("x", timeout_s=60, slot_wait_s=0.3)
    assert time.monotonic() - t0 < 2 and not marker.exists()      # nothing was started
    # Without slot_wait_s a call waits for half its timeout.
    t0 = time.monotonic()
    with pytest.raises(claude_cli.ClaudeBusy):
        claude_cli.run_claude("x", timeout_s=0.8)
    assert 0.3 < time.monotonic() - t0 < 0.75
    assert issubclass(claude_cli.ClaudeBusy, claude_cli.ClaudeError)


def test_run_claude_slot_wait_counts_against_timeout(fake_cli, held_slots):
    fake_cli("import time; time.sleep(10)")
    threading.Timer(1.0, held_slots).start()          # one run finishes after 1 s
    t0 = time.monotonic()
    with pytest.raises(claude_cli.ClaudeError, match="timed out after 2s") as e:
        claude_cli.run_claude("x", timeout_s=2.0, slot_wait_s=1.5)
    elapsed = time.monotonic() - t0
    assert not isinstance(e.value, claude_cli.ClaudeBusy)
    assert 1.8 < elapsed < 2.7                          # 1 s waiting + ~1 s running, not 1 s + 2 s
    held_slots()
    assert _all_slots_free()


def test_prune_sessions_uses_claude_config_dir(app_env):
    """Old transcripts of our headless runs go; recent ones stay. $CLAUDE_CONFIG_DIR is honoured."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(config.get_config().claude_workdir.resolve()))
    d = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / slug
    d.mkdir(parents=True)
    old, new = d / "old.jsonl", d / "new.jsonl"
    old.write_text("{}", encoding="utf-8")
    new.write_text("{}", encoding="utf-8")
    week_ago = time.time() - 7 * 86400
    os.utime(old, (week_ago, week_ago))
    assert claude_cli.claude_config_dir() == Path(os.environ["CLAUDE_CONFIG_DIR"])
    assert claude_cli.prune_sessions(max_age_days=3) == 1
    assert not old.exists() and new.exists()


def test_jobs_inline_and_dedupe():
    seen = []

    @jobs.job("t_echo", "test")
    def _echo(ctx):
        ctx.progress("working")
        seen.append(ctx.args)
        return {"ok": True}

    jid = jobs.submit("t_echo", {"a": 1})
    j = jobs.get_job(jid)
    assert j["status"] == "succeeded" and j["result"] == {"ok": True} and "working" in j["log"]
    assert seen == [{"a": 1}]


def test_jobs_failure_recorded():
    @jobs.job("t_fail", "test")
    def _fail(ctx):
        raise ValueError("boom")

    j = jobs.get_job(jobs.submit("t_fail"))
    assert j["status"] == "failed" and "boom" in j["error"]


def test_scheduler_daily_due_once():
    tz = db.tz()
    now = datetime.now(tz).replace(hour=8, minute=0, second=0, microsecond=0)
    assert scheduler._daily_due("x", 7, 0, now)
    db.set_kv("sched:x", db.now_iso() if now <= datetime.now(tz) else now.isoformat())
    # after marking at/after the slot it is no longer due today
    db.set_kv("sched:x", now.astimezone().isoformat())
    assert not scheduler._daily_due("x", 7, 0, now)
    assert scheduler._daily_due("x", 7, 0, now + timedelta(days=1))
    assert not scheduler._daily_due("y", 9, 0, now)


def test_scheduler_runs_fulltext_daily_and_sources_only_when_configured(monkeypatch):
    from research_assist import app as app_module, fulltext

    app_module._register_job_modules()
    monkeypatch.setattr(fulltext, "pdftotext_available", lambda: True)
    submitted: list[str] = []
    monkeypatch.setattr(jobs, "submit", lambda kind, *a, **k: submitted.append(kind))
    t0 = datetime.now(db.tz()).replace(hour=3, minute=45, second=0, microsecond=0)
    clock = {"now": t0}
    monkeypatch.setattr(db, "now_iso", lambda: clock["now"].isoformat())   # when the scheduler marks a run
    monkeypatch.setattr(scheduler, "_started_at", t0 - timedelta(hours=1))
    scheduler.tick(t0)
    assert "fulltext" in submitted and "sources_sync" not in submitted     # no Drive / git source yet
    db.conn().execute("INSERT INTO doc_sources(kind, ref, name, created_at) VALUES ('git', 'x', 'x', ?)",
                      (t0.isoformat(),))
    submitted.clear()
    t1 = t0 + timedelta(hours=db.get_settings().sync_interval_hours, minutes=1)
    clock["now"] = t1
    scheduler.tick(t1)
    assert "sources_sync" in submitted
    assert ("fulltext" in submitted) == (t1.date() != t0.date())           # once a day


def test_system_routes(client):
    assert client.get("/api/health").json()["ok"] is True
    st = client.get("/api/status")
    assert st.status_code == 200, st.text
    assert st.json()["brief_today"] == "none"
    s = client.put("/api/settings", json={"brief_time": "06:45"}).json()
    assert s["brief_time"] == "06:45"
    assert client.put("/api/settings", json={"brief_time": "25:00"}).status_code == 422
    assert client.put("/api/settings", json={"timezone": "Mars/Base"}).status_code == 422
    assert client.get("/api/me").json()["via"] == "dev"
    assert client.post("/api/jobs/nope").status_code == 404
