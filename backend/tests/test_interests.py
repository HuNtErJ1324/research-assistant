"""interests.py: CRUD endpoints, seeding from the library (+ GitHub), suggestions."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from research_assist import claude_cli, db, github, interests, jobs
from research_assist.claude_cli import ClaudeRun


def ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(autouse=True)
def no_gh_cli(monkeypatch):
    monkeypatch.setattr(github, "_run_gh", lambda args: None)


def load_library(fixture_text, *, added_at: str | None = None) -> dict[str, Any]:
    """Insert folders/papers/paper_folders from tests/fixtures/list_library.json directly."""
    data = json.loads(fixture_text("list_library.json"))
    c = db.conn()
    now = db.now_iso()
    added = added_at or now
    for f in data["folders"]:
        c.execute(
            "INSERT INTO folders(folder_id, name, type, parent_id, sharing_status, paper_count, synced_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f["folder_id"], f["name"], f["type"], f.get("parent_id"), f.get("sharing_status"), f["paper_count"], now),
        )
        for p in f.get("papers") or []:
            pid = p["universal_paper_id"] if p["type"] == "public" else f"ax:{p['universal_paper_id']}"
            status = "reading" if f["type"] == "default-reading" else "to_read"
            c.execute(
                "INSERT OR IGNORE INTO papers(id, title, source, status, added_at, updated_at, status_changed_at) "
                "VALUES (?, ?, 'alphaxiv', ?, ?, ?, ?)",
                (pid, p["title"], status, added, now, now),
            )
            c.execute("INSERT OR IGNORE INTO paper_folders(paper_id, folder_id) VALUES (?, ?)", (pid, f["folder_id"]))
    return data


def structured(payload: dict[str, Any]) -> ClaudeRun:
    return ClaudeRun(ok=True, structured=payload, cost_usd=0.01)


SEED_OUTPUT = {"interests": [
    {"label": "RL for LLM reasoning", "description": "GRPO-style RL with verifiable rewards.",
     "keywords": ["GRPO", "RLVR", "grpo", "reasoning RL", "policy optimization", "reward shaping", "x", "y"],
     "weight": 0.95, "source": "library"},
    {"label": "  rl for   LLM reasoning ", "description": "dup", "keywords": ["a"], "weight": 0.5, "source": "library"},
    {"label": "LLM agents", "description": "Agentic RL and tool use.", "keywords": ["agentic RL", "tool use"],
     "weight": 1.7, "source": "github"},
    {"label": "Scaling laws", "description": "Training dynamics.", "keywords": [], "weight": 0.1, "source": "weird"},
]}


# ------------------------------------------------------------------------------------------------
# CRUD
# ------------------------------------------------------------------------------------------------
def test_interest_crud_endpoints(client):
    r = client.post("/api/interests", json={"label": "  Policy   optimisation ", "keywords": ["GRPO", " grpo ", "PPO"],
                                            "weight": 0.9})
    assert r.status_code == 200, r.text
    rl = r.json()
    assert rl["label"] == "Policy optimisation" and rl["source"] == "manual" and rl["keywords"] == ["GRPO", "PPO"]
    assert rl["active"] is True and rl["rationale"] is None

    assert client.post("/api/interests", json={"label": "policy optimisation"}).status_code == 409
    paused = client.post("/api/interests", json={"label": "POLICY OPTIMISATION", "active": False, "weight": 0.95}).json()
    agents = client.post("/api/interests", json={"label": "Agents", "weight": 0.5}).json()
    assert client.post("/api/interests", json={"label": "   "}).status_code == 422
    assert client.post("/api/interests", json={"label": "x", "weight": 2}).status_code == 422

    listed = [i["id"] for i in client.get("/api/interests").json()]
    assert listed == [rl["id"], agents["id"], paused["id"]]          # active first, then weight desc

    assert client.patch(f"/api/interests/{paused['id']}", json={"active": True}).status_code == 409
    assert client.patch(f"/api/interests/{agents['id']}", json={"label": "policy OPTIMISATION"}).status_code == 409
    r = client.patch(f"/api/interests/{agents['id']}", json={"label": "LLM agents", "weight": 0.8,
                                                             "keywords": ["agentic RL"], "description": " tools "})
    assert r.status_code == 200 and r.json()["label"] == "LLM agents" and r.json()["weight"] == 0.8
    assert r.json()["description"] == "tools" and r.json()["updated_at"] >= agents["updated_at"]
    assert client.patch("/api/interests/9999", json={"active": False}).status_code == 404

    # A pre-existing duplicate (e.g. inserted by hand) doesn't block unrelated edits.
    db.conn().execute("UPDATE interests SET active = 1 WHERE id = ?", (paused["id"],))
    assert client.patch(f"/api/interests/{paused['id']}", json={"weight": 0.2}).status_code == 200
    assert client.patch(f"/api/interests/{paused['id']}", json={"label": "Policy optimisation!"}).status_code == 200
    db.conn().execute("UPDATE interests SET active = 0 WHERE id = ?", (paused["id"],))

    assert client.delete(f"/api/interests/{paused['id']}").status_code == 204
    assert client.delete(f"/api/interests/{paused['id']}").status_code == 404
    assert len(client.get("/api/interests").json()) == 2
    assert [i.label for i in interests.list_interests(active_only=True)] == ["Policy optimisation", "LLM agents"]


# ------------------------------------------------------------------------------------------------
# Seeding
# ------------------------------------------------------------------------------------------------
def test_ensure_seeded_from_library(fake_claude, fixture_text):
    data = load_library(fixture_text)
    fake_claude.queue(structured(SEED_OUTPUT))
    assert interests.ensure_seeded() == 3
    call = fake_claude.calls[0]
    assert call["json_schema"] == interests.SEED_SCHEMA and not call.get("allowed_tools")
    assert call["model"] == db.get_settings().brief_model
    prompt = call["prompt"]
    custom = [f for f in data["folders"] if f["type"] == "custom"]
    for f in custom:
        assert f"### {f['name']} ({f['paper_count']} papers)" in prompt
    assert custom[0]["papers"][0]["title"] in prompt
    assert "Want to read" not in prompt and "Private Papers" not in prompt   # only custom folders as folders
    backlog_only = [p["title"] for f in data["folders"] if f["type"] == "default-to-read" for p in f["papers"]
                    if not any(p["universal_paper_id"] == q["universal_paper_id"] for c in custom for q in c["papers"])]
    assert backlog_only and backlog_only[0] in prompt.split("## Reading backlog")[1]
    assert "## Current GitHub work" not in prompt and "and their current GitHub work" not in prompt

    got = {i.label: i for i in interests.list_interests()}
    assert set(got) == {"RL for LLM reasoning", "LLM agents", "Scaling laws"}
    rl = got["RL for LLM reasoning"]
    assert rl.keywords == ["GRPO", "RLVR", "reasoning RL", "policy optimization", "reward shaping", "x"]
    assert rl.source == "library" and rl.active and rl.weight == 0.95
    assert got["LLM agents"].weight == 1.0 and got["LLM agents"].source == "github"
    assert got["Scaling laws"].weight == 0.4 and got["Scaling laws"].keywords == ["Scaling laws"]
    assert got["Scaling laws"].source == "library"

    assert interests.ensure_seeded() == 0 and len(fake_claude.calls) == 1   # already seeded: no claude call


def test_ensure_seeded_nothing_to_learn_from(fake_claude):
    assert interests.ensure_seeded() == 0 and fake_claude.calls == []
    j = jobs.get_job(jobs.submit("interests_seed"))
    assert j["status"] == "succeeded" and j["result"]["seeded"] == 0 and "empty" in j["result"]["message"]


def test_seed_uses_github_focus_when_connected(fake_claude, fixture_text):
    load_library(fixture_text)
    github._activate("pat", "octo", "ghp_x")
    db.conn().execute(
        "INSERT INTO github_projects(full_name, html_url, summary, keywords, updated_at, included) VALUES "
        "('octo/rl-trainer', 'u', 'A GRPO trainer. You are adding KL control.', '[\"GRPO\",\"KL penalty\"]', 'now', 1),"
        "('octo/secret', 'u', 'Excluded repo.', '[\"hidden\"]', 'now', 0)"
    )
    db.set_kv(github.FOCUS_KEY, {"text": "You're building a GRPO trainer.", "at": db.now_iso()})
    fake_claude.queue(structured(SEED_OUTPUT))
    jid = jobs.submit("interests_seed")
    assert jobs.get_job(jid)["result"] == {"seeded": 3}
    prompt = fake_claude.calls[0]["prompt"]
    assert "You're building a GRPO trainer." in prompt and "octo/rl-trainer" in prompt and "KL penalty" in prompt
    assert "octo/secret" not in prompt
    j = jobs.get_job(jobs.submit("interests_seed"))
    assert j["result"]["seeded"] == 0 and j["result"]["message"] == "interests already exist"


def test_seed_job_fails_clearly_on_claude_error(fake_claude, fixture_text):
    load_library(fixture_text)
    fake_claude.queue(claude_cli.ClaudeError("claude timed out after 300s"))
    j = jobs.get_job(jobs.submit("interests_seed"))
    assert j["status"] == "failed" and "seeding interests failed" in j["error"] and "timed out" in j["error"]
    fake_claude.queue(structured({"interests": []}))
    j = jobs.get_job(jobs.submit("interests_seed"))
    assert j["status"] == "failed" and "no usable interests" in j["error"]
    assert interests.list_interests() == []


# ------------------------------------------------------------------------------------------------
# Suggestions
# ------------------------------------------------------------------------------------------------
def _signals(fixture_text) -> None:
    load_library(fixture_text, added_at=ago(90))
    c = db.conn()
    ids = [r["id"] for r in c.execute("SELECT id FROM papers WHERE id NOT LIKE 'ax:%' ORDER BY id LIMIT 4")]
    c.execute("UPDATE papers SET rating = 5 WHERE id = ?", (ids[1],))
    c.execute("UPDATE papers SET added_at = ? WHERE id = ?", (ago(2), ids[3]))
    for pid, kind, val, at in ((ids[0], "status", "done", ago(3)), (ids[1], "rating", "5", ago(4)),
                               (ids[2], "status", "done", ago(45))):
        c.execute("INSERT INTO paper_events(paper_id, kind, from_value, to_value, origin, at) VALUES (?, ?, NULL, ?, 'ui', ?)",
                  (pid, kind, val, at))
    bid = c.execute("INSERT INTO briefs(date, status, created_at) VALUES ('2026-12-01', 'ready', ?)", (ago(7),)).lastrowid
    c.execute("INSERT INTO brief_items(brief_id, paper_id, section, rank, reason, connects_to, feedback, feedback_at) "
              "VALUES (?, ?, 'new', 1, 'r', '[\"LLM agents\"]', 'saved', ?)", (bid, ids[2], ago(6)))


def titles(*ids: str) -> list[str]:
    return [db.conn().execute("SELECT title FROM papers WHERE id = ?", (i,)).fetchone()[0] for i in ids]


def test_suggest_replaces_unaccepted_and_skips_duplicates(client, fake_claude, fixture_text):
    _signals(fixture_text)
    client.post("/api/interests", json={"label": "Policy optimisation", "weight": 0.9})
    old = interests.create_interest(interests.InterestCreate(label="Old idea", active=False), source="suggested",
                                    rationale="old")
    accepted = interests.create_interest(interests.InterestCreate(label="Accepted idea", active=False),
                                         source="suggested", rationale="r")
    assert client.patch(f"/api/interests/{accepted.id}", json={"active": True}).json()["active"] is True
    client.patch(f"/api/interests/{accepted.id}", json={"active": False})      # paused later: still accepted
    rejected = interests.create_interest(interests.InterestCreate(label="Rejected idea", active=False),
                                         source="suggested")
    assert client.delete(f"/api/interests/{rejected.id}").status_code == 204

    fake_claude.queue(structured({"suggestions": [
        {"label": "policy optimisation", "description": "dup", "keywords": ["x"], "weight": 0.5, "rationale": "dup"},
        {"label": "Rejected Idea", "description": "again", "keywords": ["x"], "weight": 0.5, "rationale": "again"},
        {"label": "Tool-use RL", "description": "RL for agents that call tools.", "keywords": ["agentic RL", "tool use"],
         "weight": 0.8, "rationale": "You saved a brief item about agents."},
        {"label": "Self-distillation", "description": "On-policy distillation.", "keywords": ["on-policy distillation"],
         "weight": 0.3, "rationale": "You finished two distillation papers."},
    ]}))
    r = client.post("/api/jobs/interests_suggest")
    assert r.status_code == 202
    j = jobs.get_job(r.json()["id"])
    assert j["status"] == "succeeded", j["error"]
    assert j["result"]["suggested"] == 2 and j["result"]["replaced"] == 1

    call = fake_claude.calls[0]
    assert call["json_schema"] == interests.SUGGEST_SCHEMA and not call.get("allowed_tools")
    prompt = call["prompt"]
    pids = [r["paper_id"] for r in db.conn().execute("SELECT paper_id FROM paper_events ORDER BY id")]
    done_recent, rated, done_old = titles(*pids)
    assert done_recent in prompt.split("### Finished reading")[1].split("###")[0]
    assert done_old not in prompt.split("### Finished reading")[1].split("###")[0]
    assert f"5/5: {rated}" in prompt
    assert "[saved]" in prompt and "brief linked it to: LLM agents" in prompt
    assert "### Added to their library" in prompt
    assert "Rejected idea" in prompt.split("already rejected")[1]
    assert '"Accepted idea"' in prompt and '"Old idea"' not in prompt

    rows = {i.label: i for i in interests.list_interests()}
    assert "Old idea" not in rows and "Accepted idea" in rows and "Rejected idea" not in rows
    new = rows["Tool-use RL"]
    assert new.source == "suggested" and new.active is False and new.rationale == "You saved a brief item about agents."
    assert rows["Self-distillation"].weight == 0.4
    assert sum(1 for label in rows if label.lower() == "policy optimisation") == 1

    # Accepting a suggestion activates it and protects it from the next replacement.
    assert client.patch(f"/api/interests/{new.id}", json={"active": True}).json()["active"] is True
    fake_claude.queue(structured({"suggestions": []}))
    j = jobs.get_job(jobs.submit("interests_suggest"))
    assert j["result"]["replaced"] == 1          # only "Self-distillation" was still unaccepted
    left = {i.label for i in interests.list_interests()}
    assert {"Tool-use RL", "Accepted idea", "Policy optimisation"} <= left and "Self-distillation" not in left


def test_suggest_without_signals_is_a_noop(fake_claude, client):
    client.post("/api/interests", json={"label": "Policy optimisation"})
    j = jobs.get_job(jobs.submit("interests_suggest"))
    assert j["status"] == "succeeded" and j["result"]["suggested"] == 0 and "no reading activity" in j["result"]["message"]
    assert fake_claude.calls == []


def test_suggest_claude_failure_keeps_old_suggestions(fake_claude, fixture_text):
    _signals(fixture_text)
    interests.create_interest(interests.InterestCreate(label="Keep me", active=False), source="suggested")
    fake_claude.queue(ClaudeRun(ok=False, error="claude run ended with error_during_execution: boom"))
    j = jobs.get_job(jobs.submit("interests_suggest"))
    assert j["status"] == "failed" and "suggesting interests failed" in j["error"]
    assert [i.label for i in interests.list_interests()] == ["Keep me"]


# ------------------------------------------------------------------------------------------------
# Research projects as a signal
# ------------------------------------------------------------------------------------------------
def _projects() -> None:
    from research_assist import projects
    from research_assist.models import ProjectCreate, ProjectPatch

    projects.create_project(ProjectCreate(name="Stale Rollout Correction",
                                          description="Importance weighting for   asynchronous RL.\n" + "x" * 700))
    projects.create_project(ProjectCreate(name="Paused Thing", description="nope", status="paused"))
    hidden = projects.create_project(ProjectCreate(name="Hidden Thing", description="not for the brief"))
    projects.update_project(hidden.id, ProjectPatch(use_in_brief=False))


def test_seed_prompt_includes_research_projects(fake_claude, fixture_text):
    load_library(fixture_text)
    _projects()
    fake_claude.queue(structured(SEED_OUTPUT))
    assert interests.ensure_seeded() == 3
    prompt = fake_claude.calls[0]["prompt"]
    section = prompt.split("## Their research projects", 1)[1].split("##", 1)[0]
    assert "- Stale Rollout Correction: Importance weighting for asynchronous RL. xxx" in section
    line = next(x for x in section.splitlines() if x.startswith("- Stale"))
    assert len(line.split(": ", 1)[1]) <= 600 and line.endswith("…")
    assert "Paused Thing" not in prompt and "Hidden Thing" not in prompt
    assert "their research projects" in prompt


def test_projects_alone_seed_and_suggest(fake_claude):
    _projects()
    fake_claude.queue(structured(SEED_OUTPUT))
    assert interests.ensure_seeded() == 3                                    # empty library, no GitHub
    fake_claude.queue(structured({"suggestions": []}))
    j = jobs.get_job(jobs.submit("interests_suggest"))
    assert j["status"] == "succeeded", j["error"]
    prompt = fake_claude.calls[1]["prompt"]
    assert "## Their research projects" in prompt and "Stale Rollout Correction" in prompt
    assert "a research project no interest covers yet" in prompt
