"""brief.py: context building, the 'brief' job (agent run, verification, storage), fallback, feedback,
rendering. No network: fake_claude for the agent, respx for arXiv, interests/github monkeypatched."""

from __future__ import annotations

import json
import threading
from typing import Any

import httpx
import pytest
import respx

from research_assist import arxiv, brief, claude_cli, db, embeddings, jobs, library_jobs, papers, search
from research_assist.claude_cli import ClaudeError, ClaudeRun, ToolCall
from research_assist.models import Interest, PaperPatch

assert library_jobs  # registers the 'enrich' / 'embed' jobs the brief chains

DATE = "2026-12-08"
ARXIV_ROUTE = arxiv.API_URL


# ------------------------------------------------------------------------------------------------
# Fixtures and helpers
# ------------------------------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def env(monkeypatch, fake_claude):
    monkeypatch.setattr(papers, "submit_outbox", lambda: None)
    monkeypatch.setattr(arxiv, "_sleep", lambda s: None)
    embeddings.set_backend(embeddings.hashed_bow_embed, embeddings.hashed_bow_embed)
    yield
    embeddings.reset_backend()


def interest(i: int, label: str, keywords: list[str], weight: float, description: str = "") -> Interest:
    now = db.now_iso()
    return Interest(id=i, label=label, description=description, keywords=keywords, weight=weight,
                    source="manual", created_at=now, updated_at=now)


@pytest.fixture
def signals(monkeypatch):
    """Interests + a connected GitHub with one project (the signals module is monkeypatched)."""
    from research_assist import github, interests

    state: dict[str, Any] = {
        "interests": [
            interest(1, "Policy optimisation", ["GRPO", "policy optimization", "variance reduction"], 0.9,
                     "Group relative policy optimization and RLVR for reasoning models"),
            interest(2, "Distillation", ["on-policy distillation", "self-distillation"], 0.7),
            interest(3, "Scaling Laws", ["scaling laws", "data mixtures"], 0.4),
        ],
        "seeded": 0,
        "connected": True,
    }
    monkeypatch.setattr(interests, "list_interests",
                        lambda active_only=False: [i for i in state["interests"] if i.active or not active_only],
                        raising=False)

    def ensure_seeded():
        if isinstance(state["seeded"], Exception):
            raise state["seeded"]
        return state["seeded"]

    monkeypatch.setattr(interests, "ensure_seeded", ensure_seeded, raising=False)
    monkeypatch.setattr(github, "is_connected", lambda: state["connected"], raising=False)
    monkeypatch.setattr(github, "focus_summary", lambda: "Building rl-lab: GRPO variance reduction for math RL.",
                        raising=False)
    monkeypatch.setattr(github, "active_projects", lambda included_only=True: [{
        "full_name": "me/rl-lab", "summary": "GRPO trainer with variance-reduced advantage estimates",
        "keywords": ["GRPO", "advantage estimation"], "description": "RL lab", "last_activity_at": db.now_iso(),
    }], raising=False)
    return state


@pytest.fixture
def no_signals(monkeypatch):
    from research_assist import github, interests

    monkeypatch.setattr(interests, "list_interests", lambda active_only=False: [], raising=False)
    monkeypatch.setattr(interests, "ensure_seeded", lambda: 0, raising=False)
    monkeypatch.setattr(github, "is_connected", lambda: False, raising=False)


def add(pid: str, title: str, abstract: str = "", status: str = "to_read", **extra: Any) -> str:
    papers.upsert_paper({"arxiv_id": pid, "title": title, "abstract": abstract, "source": "alphaxiv", **extra},
                        origin="alphaxiv_sync", status=status)
    return pid


def set_cols(pid: str, **cols: Any) -> None:
    db.conn().execute(f"UPDATE papers SET {', '.join(f'{k} = ?' for k in cols)} WHERE id = ?", (*cols.values(), pid))


GRPO, MIX, OPD, AGENTS, LONGCTX, CV, INBOX, ARCH = (
    "2501.00001", "2501.00002", "2501.00003", "2501.00004", "2501.00005", "2501.00006", "2501.00007", "2501.00008")
TITLES = {
    GRPO: "Group Relative Policy Optimization with Variance Reduction",
    MIX: "Scaling Laws for Data Mixtures in Pretraining",
    OPD: "On-Policy Distillation for Reasoning Models",
    AGENTS: "Self-Evolving Agents with Tool Memory",
    LONGCTX: "Long Context via State Space Hybrids",
    CV: "Image Segmentation with Convolutional Priors",
    INBOX: "A Previously Suggested Paper",
    ARCH: "An Archived Paper",
}


@pytest.fixture
def library():
    add(GRPO, TITLES[GRPO], "GRPO policy optimization with variance reduction for math reasoning RL.")
    add(MIX, TITLES[MIX], "Scaling laws that predict loss from data mixtures.")
    add(OPD, TITLES[OPD], "On-policy distillation: the student samples, the teacher scores.", priority=2)
    add(AGENTS, TITLES[AGENTS], "Agents that rewrite their own tools.", status="reading")
    add(LONGCTX, TITLES[LONGCTX], "Hybrid SSM attention for long context.", status="done")
    add(CV, TITLES[CV], "Convolutional priors for segmentation of medical images.")
    add(INBOX, TITLES[INBOX], "Suggested by an earlier brief.", status="inbox")
    add(ARCH, TITLES[ARCH], "Shelved.", status="archived")
    set_cols(AGENTS, started_at="2026-11-20T12:00:00Z")
    set_cols(LONGCTX, finished_at="2026-12-01T12:00:00Z", rating=5, notes="Great ablations. " * 40)
    return TITLES


def arxiv_xml(entries: list[tuple[str, str, str]]) -> str:
    body = "".join(
        f"<entry><id>http://arxiv.org/abs/{aid}v1</id><title>{title}</title>"
        f"<summary>Abstract of {title}.</summary><published>{pub}T00:00:00Z</published>"
        f"<updated>{pub}T00:00:00Z</updated><author><name>Ada Author</name></author>"
        f"<arxiv:primary_category term=\"cs.LG\"/><category term=\"cs.LG\"/></entry>"
        for aid, title, pub in entries
    )
    return ('<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom" '
            f'xmlns:arxiv="http://arxiv.org/schemas/atom">{body}</feed>')


class FakeArxiv:
    """Serves id_list and ti:"..." queries from a small in-memory catalogue."""

    def __init__(self) -> None:
        self.papers: dict[str, tuple[str, str, str]] = {}
        self.requests: list[dict[str, str]] = []
        self.down = False

    def add(self, aid: str, title: str, published: str = "2026-12-05") -> None:
        self.papers[aid] = (aid, title, published)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        self.requests.append(params)
        if self.down:
            return httpx.Response(503)
        if params.get("id_list"):
            entries = [self.papers[i] for i in params["id_list"].split(",") if i in self.papers]
        else:
            phrase = params["search_query"].removeprefix('ti:"').removesuffix('"')
            entries = [e for e in self.papers.values() if phrase in arxiv.normalize_title(e[1])]
        return httpx.Response(200, text=arxiv_xml(entries))


NEW_A = ("2612.08461", "Causally De-duplicated On-Policy Distillation")
NEW_B = ("2611.30325", "Verifiable On-Policy Distillation")
NEW_C = ("2612.10449", "Teaching through Trajectories: Shaping Student Reasoning with On-Policy Distillation")


@pytest.fixture
def fake_arxiv():
    fa = FakeArxiv()
    fa.add(*NEW_A, "2026-12-05")
    fa.add(*NEW_B, "2026-11-23")
    fa.add(*NEW_C, "2026-12-07")
    fa.add("2101.00001", "An Old Paper About Something Else", "2021-01-01")
    with respx.mock(assert_all_called=False) as mock:
        mock.get(ARXIV_ROUTE).mock(side_effect=fa)
        yield fa


def item(pid: str, title: str, reason: str = "Extends the GRPO variance trick you're using in me/rl-lab.",
         takeaways: list[str] | None = None, est: int = 20, connects: list[str] | None = None) -> dict[str, Any]:
    return {"paper_id": pid, "title": title, "reason": reason, "takeaways": takeaways or [],
            "est_minutes": est, "connects_to": connects if connects is not None else ["Policy optimisation"]}


def output(focus: dict | None, skim: list[dict], new: list[dict], nudges: list[str] | None = None) -> dict:
    return {
        "headline": "Variance reduction everywhere: GRPO meets on-policy distillation",
        "intro_md": "Today is about **lower-variance** policy gradients.",
        "focus": focus, "skim": skim, "new": new,
        "nudges": nudges if nudges is not None else ["You started *Self-Evolving Agents* 18 days ago."],
    }


def search_call(**kw: Any) -> ToolCall:
    """A finished alphaXiv search (every real brief run makes some)."""
    return ToolCall(id="s0", name=claude_cli.alphaxiv_tool("get_for_you_feed"), input={"limit": 40},
                    result_text='{"papers":[]}', **kw)


def agent_run(structured: Any, tool_calls: list[ToolCall] | None = None, **kw: Any) -> ClaudeRun:
    fields = {"ok": True, "cost_usd": 0.42, "duration_ms": 1234, "num_turns": 12, "subtype": "success", **kw}
    return ClaudeRun(structured=structured, tool_calls=[search_call()] if tool_calls is None else tool_calls,
                     **fields)


def happy_output() -> dict:
    return output(
        item(GRPO, TITLES[GRPO], takeaways=["Halves gradient variance", "Same compute"], est=60),
        [item(OPD, TITLES[OPD], est=10), item(MIX, TITLES[MIX], est=8)],
        [item(*NEW_A, takeaways=["Dedupes causal tokens"]), item(*NEW_B)],
    )


def run_job(args: dict | None = None) -> dict:
    jid = jobs.submit("brief", args if args is not None else {"date": DATE})
    return jobs.get_job(jid)


def items_by_section(b) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {"focus": [], "skim": [], "new": []}
    for i in b.items:
        out[i.section].append(i.paper.id)
    return out


# ------------------------------------------------------------------------------------------------
# Context
# ------------------------------------------------------------------------------------------------
def _previous_brief(date: str, items: list[tuple[str, str, str | None]]) -> int:
    c = db.conn()
    bid = c.execute("INSERT INTO briefs(date, status, kind, created_at) VALUES (?, 'ready', 'ai', ?)",
                    (date, db.now_iso())).lastrowid
    for n, (pid, section, fb) in enumerate(items, start=1):
        c.execute("INSERT INTO brief_items(brief_id, paper_id, section, rank, reason, feedback, feedback_at) "
                  "VALUES (?, ?, ?, ?, 'r', ?, ?)", (bid, pid, section, n, fb, db.now_iso() if fb else None))
    return bid


def test_build_context_contents(library, signals):
    _previous_brief("2026-12-06", [(MIX, "focus", "up"), (INBOX, "new", "dismissed")])
    _previous_brief("2026-10-01", [(CV, "skim", "down")])  # older than 30 days / 7 briefs window still counts 7
    ctx = brief.build_context(DATE)
    json.dumps(ctx)  # JSON-serialisable

    assert ctx["today"] == DATE and ctx["new_since"] == "2026-11-28"
    assert ctx["interests_source"] == "configured"
    assert [i["label"] for i in ctx["interests"]] == ["Policy optimisation", "Distillation", "Scaling Laws"]
    assert ctx["github"]["projects"] == [{"name": "me/rl-lab", "summary": "GRPO trainer with variance-reduced "
                                          "advantage estimates", "keywords": ["GRPO", "advantage estimation"]}]
    assert "rl-lab" in ctx["github"]["focus_summary"]
    assert ctx["reading_now"] == [{"id": AGENTS, "title": TITLES[AGENTS], "started_at": "2026-11-20",
                                   "days_in_progress": 18}]
    done = ctx["recently_done"]
    assert [d["id"] for d in done] == [LONGCTX] and done[0]["rating"] == 5 and len(done[0]["notes"]) <= 300
    assert {(f["id"], f["feedback"]) for f in ctx["feedback"]} == {(MIX, "up"), (INBOX, "dismissed")}
    assert set(ctx["recently_featured"]) == {MIX, INBOX, CV}

    cands = {c["id"]: c for c in ctx["backlog_candidates"]}
    assert set(cands) == {GRPO, MIX, OPD, CV}                      # to_read only
    assert ctx["backlog_candidates"][0]["id"] == GRPO              # best fit with the RL interest + project
    assert cands[GRPO]["score"] > cands[CV]["score"]
    assert cands[MIX]["last_featured"] == "2026-12-06" and "last_featured" not in cands[GRPO]
    assert cands[OPD]["priority"] == 2 and len(cands[GRPO]["abstract"]) <= brief.ABSTRACT_CHARS
    assert ctx["library_ids"] == []                                # all older than a new paper can be
    assert ctx["counts"] == {"backlog": 4, "reading": 1, "done_last_7_days": 1, "library": 7}
    assert ctx["settings"] == {"new_count": 5, "skim_count": 3}
    assert brief.build_context(DATE) == ctx                        # deterministic


def test_build_context_ranking_inputs(monkeypatch, signals):
    for n in range(50):
        add(f"2502.{n:05d}", f"Filler paper number {n}", "nothing relevant", priority=0)
    add("2503.00001", "Pinned but unrelated", "x", priority=3)
    seen: dict[str, Any] = {}
    real = search.rank_by_profile

    def spy(profile, **kw):
        seen["profile"], seen["kw"] = profile, kw
        ranked = real(profile, **kw)
        pinned = [r for r in ranked if r[0] == "2503.00001"]
        return [r for r in ranked if r[0] != "2503.00001"] + pinned   # force the pinned paper last

    monkeypatch.setattr(search, "rank_by_profile", spy)
    ctx = brief.build_context(DATE)
    assert seen["kw"]["statuses"] == ("to_read",)
    weights = [w for _, w in seen["profile"]]
    assert weights == [0.9, 0.7, 0.4, 0.6]                        # interests by weight, then the project at 0.6
    assert "GRPO" in seen["profile"][0][0] and "variance reduction" in seen["profile"][0][0]
    assert seen["profile"][3][0].startswith("rl-lab:")
    ids = [c["id"] for c in ctx["backlog_candidates"]]
    assert len(ids) == brief.BACKLOG_LIMIT + 1 and ids[-1] == "2503.00001"   # top 40 + every priority >= 2


def test_build_context_respects_size_budget(signals):
    long_abstract = "reinforcement learning policy optimization " * 80
    for n in range(300):
        add(f"2504.{n:05d}", f"GRPO variant number {n} for reasoning", long_abstract, priority=2 if n % 2 else 0)
    ctx = brief.build_context(DATE)
    size = len(json.dumps(ctx, ensure_ascii=False, separators=(",", ":")).encode())   # as embedded in the prompt
    assert size <= brief.CONTEXT_BUDGET
    assert len(ctx["backlog_candidates"]) >= 10
    assert ctx["library_ids"] == [] and ctx["counts"]["library"] == 300   # 2504.* ids can't be new any more


def _bulk_insert(rows: list[tuple[str, str, str]], abstract: str = "") -> None:
    """(id, status, title) rows straight into papers (fast, for libraries of thousands)."""
    now = db.now_iso()
    with db.transaction() as tx:
        for pid, status, title in rows:
            tx.execute(
                "INSERT INTO papers(id, arxiv_id, title, abstract, source, status, added_at, updated_at, "
                "status_changed_at) VALUES (?, ?, ?, ?, 'import', ?, ?, ?, ?)",
                (pid, pid if pid[0].isdigit() else None, title, abstract, status, now, now, now))


def test_library_ids_hold_only_recent_arxiv_ids(signals):
    # 45 days before 2026-12-08 is 2026-10-24: ids from 2610 on can still be "new"
    _bulk_insert([("2612.00001", "done", "a"), ("2610.00002", "archived", "b"), ("2609.99999", "to_read", "c"),
                  ("2612.00003", "inbox", "d"), ("doi:10.1145/3442188.3445922", "done", "e"),
                  ("zotero:ABCD1234", "to_read", "f"), ("hep-th/9901001", "done", "g")])
    ctx = brief.build_context(DATE)
    assert ctx["library_ids"] == ["2612.00001", "2610.00002"]      # newest first; no inbox, DOI, Zotero, old ids
    assert ctx["counts"]["library"] == 6


def test_big_library_does_not_starve_the_backlog(signals):
    """A whole-library Zotero import (DOI keys) or a large recent arXiv library leaves the backlog intact."""
    abstract = "reinforcement learning policy optimization for reasoning models " * 12   # ~780 chars
    _bulk_insert([(f"2601.{n:05d}", "to_read", f"GRPO variant {n} for reasoning") for n in range(60)], abstract)
    _bulk_insert([(f"doi:10.1145/3442188.{n:07d}", "done", f"Imported paper {n}") for n in range(3000)])
    ctx = brief.build_context(DATE)
    size = len(json.dumps(ctx, ensure_ascii=False, separators=(",", ":")).encode())
    assert size <= brief.CONTEXT_BUDGET and ctx["counts"]["library"] == 3060
    assert ctx["library_ids"] == []
    cands = ctx["backlog_candidates"]
    assert len(cands) == brief.BACKLOG_LIMIT and all(len(c["abstract"]) == brief.ABSTRACT_CHARS for c in cands)

    # 3000 recent arXiv papers: the id hint is cut down before any backlog abstract is touched
    _bulk_insert([(f"2612.{n:05d}", "done", f"Recent paper {n}") for n in range(3000)])
    ctx = brief.build_context(DATE)
    size = len(json.dumps(ctx, ensure_ascii=False, separators=(",", ":")).encode())
    assert size <= brief.CONTEXT_BUDGET
    assert ctx["library_ids"] == [f"2612.{n:05d}" for n in range(2999, 2999 - brief.LIBRARY_IDS_KEEP, -1)]
    cands = ctx["backlog_candidates"]
    assert len(cands) == brief.BACKLOG_LIMIT and all(len(c["abstract"]) == brief.ABSTRACT_CHARS for c in cands)


def test_fit_budget_trims_other_sections_before_the_backlog():
    def cand(n: int) -> dict[str, Any]:
        return {"id": f"2601.{n:05d}", "title": f"T{n}", "abstract": "x" * brief.ABSTRACT_CHARS}

    ctx = {
        "interests": [{"label": f"I{n}", "description": "d" * 500, "keywords": [f"k{k}" for k in range(12)],
                       "weight": 0.5} for n in range(40)],
        "projects": [], "github": None, "reading_now": [],
        "recently_done": [{"id": f"d{n}", "notes": "n" * 300} for n in range(20)],
        "feedback": [{"id": f"f{n}", "title": "t" * 100, "feedback": "up"} for n in range(40)],
        "backlog_candidates": [cand(n) for n in range(40)],
        "library_ids": [f"2612.{n:05d}" for n in range(2000)],
    }
    brief._fit_budget(ctx, budget=60_000)
    assert len(db.dumps(ctx).encode()) <= 60_000
    assert len(ctx["library_ids"]) == brief.LIBRARY_IDS_KEEP and len(ctx["feedback"]) == 20
    assert all(len(i["description"]) <= 250 for i in ctx["interests"])
    assert len(ctx["backlog_candidates"]) == 40
    assert all(len(c["abstract"]) == brief.ABSTRACT_CHARS for c in ctx["backlog_candidates"])


def test_library_profile_when_no_interests(no_signals, library):
    c = db.conn()
    now = db.now_iso()
    c.execute("INSERT INTO folders(folder_id, name, type, paper_count, synced_at) VALUES ('f1', 'Policy optimisation', "
              "'custom', 2, ?)", (now,))
    c.execute("INSERT INTO folders(folder_id, name, type, paper_count, synced_at) VALUES ('f2', 'Want to read', "
              "'default-to-read', 1, ?)", (now,))
    for pid, fid in ((GRPO, "f1"), (OPD, "f1"), (MIX, "f2")):
        c.execute("INSERT INTO paper_folders(paper_id, folder_id) VALUES (?, ?)", (pid, fid))
    ctx = brief.build_context(DATE)
    assert ctx["interests_source"] == "library_folders"
    assert [i["label"] for i in ctx["interests"]] == ["Policy optimisation"]
    assert TITLES[GRPO] in ctx["interests"][0]["description"]
    assert ctx["github"] is None
    cands = {c["id"]: c for c in ctx["backlog_candidates"]}
    assert cands[GRPO]["folders"] == ["Policy optimisation"] and cands[MIX]["folders"] == []


def test_interests_module_failure_falls_back_to_table(monkeypatch, library):
    from research_assist import github, interests

    def boom(active_only=False):
        raise RuntimeError("not ready")

    monkeypatch.setattr(interests, "list_interests", boom, raising=False)
    monkeypatch.setattr(github, "is_connected", lambda: (_ for _ in ()).throw(RuntimeError("x")), raising=False)
    now = db.now_iso()
    db.conn().execute("INSERT INTO interests(label, description, keywords, weight, source, active, created_at, "
                      "updated_at) VALUES ('RL', 'policy gradients', '[\"GRPO\"]', 0.8, 'manual', 1, ?, ?)", (now, now))
    ctx = brief.build_context(DATE)
    assert ctx["interests"] == [{"label": "RL", "description": "policy gradients", "keywords": ["GRPO"], "weight": 0.8}]
    assert ctx["github"] is None


# ------------------------------------------------------------------------------------------------
# The job
# ------------------------------------------------------------------------------------------------
def test_brief_job_happy_path(library, signals, fake_claude, fake_arxiv, fixture_text):
    discover = fixture_text("discover_papers.txt")

    def handler(prompt, **kw):
        ev = kw["on_event"]
        ev({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t0", "name": "ToolSearch",
                                                          "input": {"query": "select:..."}}]}})
        ev({"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": "t1", "name": claude_cli.alphaxiv_tool("discover_papers"),
            "input": {"question": "new GRPO variance reduction work", "keywords": ["GRPO"]}}]}})
        ev({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1",
                                                     "content": [{"type": "text", "text": discover}]}]}})
        ev({"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": "t2", "name": claude_cli.alphaxiv_tool("get_paper_content"),
            "input": {"url": "https://arxiv.org/abs/2612.08461"}}]}})
        discover_call = ToolCall(id="t1", name=claude_cli.alphaxiv_tool("discover_papers"), input={},
                                 result_text=discover)
        return agent_run(happy_output(), tool_calls=[discover_call])

    fake_claude.handler = handler
    job = run_job()
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["kind"] == "ai" and job["result"]["items"] == 5 and job["result"]["date"] == DATE
    assert sorted(job["result"]["added"]) == sorted([NEW_A[0], NEW_B[0]])
    log = job["log"]
    assert "searching alphaXiv: new GRPO variance reduction work" in log
    assert f"reading {NEW_A[1]}" in log and "loading alphaXiv tools" in log
    assert "brief ready: 1 focus, 2 quick reads, 2 new" in log

    call = fake_claude.calls[0]
    assert call["model"] == "sonnet" and call["json_schema"] == brief.OUTPUT_SCHEMA
    assert call["max_turns"] == brief.AGENT_MAX_TURNS and call["effort"] == "medium"
    assert call["timeout_s"] == brief.AGENT_TIMEOUT_S
    assert set(call["allowed_tools"]) == {claude_cli.alphaxiv_tool(t) for t in brief.AGENT_TOOLS}
    assert '"today":"2026-12-08"' in call["prompt"] and GRPO in call["prompt"]
    assert "select:mcp__claude_ai_Alphaxiv__discover_papers" in call["prompt"]

    b = brief.get_brief(DATE)
    assert b.status == "ready" and b.kind == "ai" and b.error is None
    assert b.headline.startswith("Variance reduction") and "lower-variance" in b.intro_md
    assert b.model == "sonnet" and b.cost_usd == 0.42 and b.duration_ms is not None
    assert items_by_section(b) == {"focus": [GRPO], "skim": [OPD, MIX], "new": [NEW_A[0], NEW_B[0]]}
    assert [i.rank for i in b.items] == [1, 1, 2, 1, 2]
    focus = b.items[0]
    assert focus.takeaways == ["Halves gradient variance", "Same compute"] and focus.est_minutes == 60
    assert focus.connects_to == ["Policy optimisation"]
    assert b.nudges == ["You started *Self-Evolving Agents* 18 days ago."]

    new_paper = papers.get_paper(NEW_A[0])
    assert new_paper["status"] == "inbox" and new_paper["source"] == "brief"
    assert new_paper["abstract"] == f"Abstract of {NEW_A[1]}." and new_paper["published_date"] == "2026-12-05"
    assert "Rutgers University" in new_paper["orgs"]          # from the alphaXiv discover result
    row = db.conn().execute("SELECT content, markdown FROM briefs WHERE date = ?", (DATE,)).fetchone()
    assert json.loads(row["content"])["focus"]["paper_id"] == GRPO
    assert f"[{TITLES[GRPO]}](https://www.alphaxiv.org/abs/{GRPO})" in row["markdown"]
    embed = jobs.last_job("embed")
    assert embed is not None and sorted(embed["args"]["paper_ids"]) == sorted([NEW_A[0], NEW_B[0]])
    # one batched arXiv request for the two new ids, no title searches
    assert len(fake_arxiv.requests) == 1 and set(fake_arxiv.requests[0]["id_list"].split(",")) == {NEW_A[0], NEW_B[0]}


def test_hallucinated_and_mismatched_ids_are_dropped(library, signals, fake_claude, fake_arxiv):
    out = output(item(GRPO, TITLES[GRPO]), [], [
        item(*NEW_A),
        item("2612.99999", "A Paper That Does Not Exist"),                   # unknown id, unknown title
        item(NEW_B[0], "Completely Different Title About Robots"),          # real id, wrong title
        item("not-an-id", "Another Invented Title"),                        # not an arXiv id at all
        item("2101.00001", "An Old Paper About Something Else"),            # real but not new
    ])
    fake_claude.queue(agent_run(out))
    job = run_job()
    assert job["status"] == "succeeded", job["error"]
    b = brief.get_brief(DATE)
    assert items_by_section(b)["new"] == [NEW_A[0]]
    for pid in ("2612.99999", NEW_B[0], "2101.00001"):
        assert papers.get_paper(pid) is None
    assert "dropped 2612.99999" in job["log"] and f"that id is “{NEW_B[1]}”" in job["log"]
    assert "not new" in job["log"]


def test_title_search_recovers_wrong_id(library, signals, fake_claude, fake_arxiv):
    out = output(item(GRPO, TITLES[GRPO]), [], [item("2612.10450", NEW_C[1])])   # off-by-one id
    fake_claude.queue(agent_run(out))
    job = run_job()
    assert job["status"] == "succeeded", job["error"]
    assert items_by_section(brief.get_brief(DATE))["new"] == [NEW_C[0]]
    assert papers.get_paper("2612.10450") is None and papers.get_paper(NEW_C[0])["status"] == "inbox"
    assert f"→ {NEW_C[0]}" in job["log"]
    assert any("search_query" in r for r in fake_arxiv.requests)


def test_titles_match_handles_short_forms():
    full = "DeepSeek-R1: Incentivizing Reasoning Capability in LLMs via Reinforcement Learning"
    assert brief.titles_match("DeepSeek-R1", full)
    assert brief.titles_match("Deepseek R1: incentivizing reasoning capability in LLMs via RL", full)
    assert not brief.titles_match("Attention", "Attention Is All You Need")
    assert not brief.titles_match("Scaling Laws for Neural Language Models", full)


def test_dedupe_and_count_enforcement(library, signals, fake_claude, fake_arxiv):
    db.update_settings({"brief_skim_count": 1, "brief_new_count": 1})
    out = output(
        item(GRPO, TITLES[GRPO]),
        [item(GRPO, TITLES[GRPO]), item(OPD, TITLES[OPD]), item(MIX, TITLES[MIX])],
        [item(MIX, TITLES[MIX]), item(CV, TITLES[CV]), item(*NEW_A), item(*NEW_B)],
    )
    fake_claude.queue(agent_run(out))
    job = run_job()
    assert job["status"] == "succeeded", job["error"]
    b = brief.get_brief(DATE)
    # GRPO duplicate dropped from skim; MIX is over the skim limit; MIX (dup) and CV (library) dropped from new;
    # only the first new paper fits new_count=1 and the second is never added to the inbox.
    assert items_by_section(b) == {"focus": [GRPO], "skim": [OPD], "new": [NEW_A[0]]}
    assert papers.get_paper(NEW_B[0]) is None
    assert "already in your library" in job["log"] and "dropped duplicate" in job["log"]


def test_skim_promoted_when_focus_unusable(library, signals, fake_claude, fake_arxiv):
    out = output(item("2612.99999", "Invented Focus Paper"), [item(OPD, TITLES[OPD]), item(MIX, TITLES[MIX])], [])
    fake_claude.queue(agent_run(out))
    run_job()
    assert items_by_section(brief.get_brief(DATE)) == {"focus": [OPD], "skim": [MIX], "new": []}


def test_library_id_with_wrong_title_is_remapped_or_dropped(library, signals, fake_claude, fake_arxiv):
    out = output(item(MIX, TITLES[GRPO]), [item(OPD, "Some Unrelated Title That Matches Nothing")], [])
    fake_claude.queue(agent_run(out))
    job = run_job()
    assert items_by_section(brief.get_brief(DATE)) == {"focus": [GRPO], "skim": [], "new": []}
    assert f"title belongs to {GRPO}" in job["log"]


def test_arxiv_down_verifies_against_tool_results(library, signals, fake_claude, fake_arxiv, fixture_text):
    fake_arxiv.down = True
    discover = ToolCall(id="t1", name=claude_cli.alphaxiv_tool("discover_papers"), input={},
                        result_text=fixture_text("discover_papers.txt"))
    out = output(item(GRPO, TITLES[GRPO]), [], [item(*NEW_A), item("2612.99999", "Not In Any Tool Result")])
    fake_claude.queue(agent_run(out, tool_calls=[discover]))
    job = run_job()
    assert job["status"] == "succeeded", job["error"]
    assert items_by_section(brief.get_brief(DATE))["new"] == [NEW_A[0]]
    p = papers.get_paper(NEW_A[0])
    assert p["title"] == NEW_A[1] and p["published_date"] == "2026-12-05" and p["status"] == "inbox"
    assert jobs.last_job("enrich")["args"] == {"paper_ids": [NEW_A[0]]}
    assert "arXiv unavailable" in job["log"]


def test_brief_without_alphaxiv_is_marked_incomplete(library, signals, fake_claude, fake_arxiv):
    """Connector needs auth: the agent still answers from the backlog, but the brief says new-paper search
    did not happen (in the brief, its markdown and the job result), instead of passing for a full brief."""
    fake_claude.queue(agent_run(output(item(GRPO, TITLES[GRPO]), [item(OPD, TITLES[OPD])], []), tool_calls=[],
                                mcp_status={"claude.ai Alphaxiv": "needs-auth"}))
    job = run_job()
    assert job["status"] == "succeeded", job["error"]
    b = brief.get_brief(DATE)
    assert b.status == "ready" and b.kind == "ai" and items_by_section(b)["new"] == []
    assert "not connected" in b.error and "needs-auth" in b.error and "no new papers were searched" in b.error
    assert job["result"]["warning"] == b.error
    assert "no new papers were searched" in job["progress"] and "not connected in this run" in job["log"]
    md = db.conn().execute("SELECT markdown FROM briefs WHERE id = ?", (b.id,)).fetchone()[0]
    assert "> **Incomplete brief:** alphaXiv was not connected" in md
    assert brief.render_markdown(b).index("Incomplete brief") < brief.render_markdown(b).index("## Focus")


def test_brief_whose_searches_all_failed_is_marked_incomplete(library, signals, fake_claude, fake_arxiv):
    failed = ToolCall(id="t1", name=claude_cli.alphaxiv_tool("discover_papers"), input={},
                      result_text="Error: upstream timeout", is_error=True)
    read = ToolCall(id="t2", name=claude_cli.alphaxiv_tool("get_paper_content"), input={}, result_text="report")
    fake_claude.queue(agent_run(output(item(GRPO, TITLES[GRPO]), [], []), tool_calls=[failed, read],
                                mcp_status={"claude.ai Alphaxiv": "connected"}))
    run_job()
    b = brief.get_brief(DATE)
    assert b.kind == "ai" and b.error.startswith("No alphaXiv search succeeded")

    # one successful search is enough for a complete brief, and regenerating clears the old warning
    fake_claude.queue(agent_run(output(item(GRPO, TITLES[GRPO]), [], []), tool_calls=[failed, search_call()],
                                mcp_status={"claude.ai Alphaxiv": "connected"}))
    job = run_job({"date": DATE, "force": True})
    b = brief.get_brief(DATE)
    assert b.error is None and "warning" not in job["result"]
    assert "Incomplete brief" not in brief.render_markdown(b)


def test_brief_with_new_papers_off_is_complete_without_searching(library, signals, fake_claude, fake_arxiv):
    """brief_new_count 0: the prompt skips the search step, and a run with no search is not flagged."""
    db.update_settings({"brief_new_count": 0})
    prompt = brief.build_prompt(brief.build_context(DATE))
    assert "Skip the search for new work" in prompt and "discover_papers, at most" not in prompt
    assert "new: leave it empty" in prompt and "new: up to 0" not in prompt

    fake_claude.queue(agent_run(output(item(GRPO, TITLES[GRPO]), [item(OPD, TITLES[OPD])], []), tool_calls=[],
                                mcp_status={"claude.ai Alphaxiv": "connected"}))
    job = run_job()
    b = brief.get_brief(DATE)
    assert b.kind == "ai" and b.error is None and "warning" not in job["result"]
    assert "no new papers were searched" not in job["progress"]
    assert "Incomplete brief" not in brief.render_markdown(b)


def test_done_papers_without_finished_at_are_tolerated(library, signals, fake_claude, fake_arxiv):
    """Papers imported as done get finished_at NULL: they are not 'recently done' or 'done this week',
    and the context, the agent brief and the fallback still build."""
    set_cols(LONGCTX, finished_at=None)
    add("2501.00099", "Imported Done Paper", "Read long ago.", status="done")
    set_cols("2501.00099", finished_at=None)
    ctx = brief.build_context(DATE)
    assert ctx["recently_done"] == [] and ctx["counts"]["done_last_7_days"] == 0
    brief.build_prompt(ctx)

    fake_claude.queue(agent_run(happy_output()))
    assert run_job()["status"] == "succeeded"
    fake_claude.queue(ClaudeError("boom"))
    job = run_job({"date": DATE, "force": True})
    assert job["status"] == "succeeded" and brief.get_brief(DATE).kind == "fallback"


def test_prompt_reads_new_papers_with_focused_pdf_queries(library, signals):
    """Whole-paper text of a new paper comes back as an unreadable 2 KB preview, so new papers are read
    with answer_pdf_queries (focused queries), which must be in the agent's allowlist."""
    assert "answer_pdf_queries" in brief.AGENT_TOOLS
    prompt = brief.build_prompt(brief.build_context(DATE))
    assert claude_cli.alphaxiv_tool("answer_pdf_queries") in prompt                  # loaded by ToolSearch
    step4 = prompt[prompt.index("4. Read the focus"):prompt.index("5. nudges")]
    assert "answer_pdf_queries (paper \"<id>\") with 2-3 focused queries" in step4
    assert "method" in step4 and "main quantitative result" in step4 and "limitations" in step4
    assert "focus: get_paper_content" in step4 and "saved to a file" in step4
    assert "Call get_paper_content (url \"https://arxiv.org/abs/<id>\") for the focus and the top 2 new" not in prompt
    p = brief._AgentProgress(type("Ctx", (), {"progress": lambda self, m: None})(), {NEW_A[0]: NEW_A[1]})
    assert p.describe(claude_cli.alphaxiv_tool("answer_pdf_queries"),
                      {"paper": NEW_A[0], "queries": ["method"]}) == f"reading {NEW_A[1]}"


# ------------------------------------------------------------------------------------------------
# Fallback and failure
# ------------------------------------------------------------------------------------------------
def test_fallback_when_agent_errors(library, signals, fake_claude):
    fake_claude.queue(ClaudeError("claude timed out after 1200s"))
    job = run_job()
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["kind"] == "fallback" and "timed out" in job["result"]["error"]
    b = brief.get_brief(DATE)
    assert b.status == "ready" and b.kind == "fallback" and "timed out" in b.error
    sections = items_by_section(b)
    assert sections["focus"] == [GRPO] and len(sections["skim"]) == 3 and sections["new"] == []
    assert GRPO not in sections["skim"]
    assert "Policy optimisation" in b.items[0].reason and b.items[0].connects_to[0] == "Policy optimisation"
    assert any("18 days ago" in n for n in b.nudges)
    assert b.cost_usd is None and b.model is None
    assert "Assembled from your backlog" in db.conn().execute(
        "SELECT markdown FROM briefs WHERE id = ?", (b.id,)).fetchone()[0]


@pytest.mark.parametrize(("bin_ok", "signed_in", "why"), [
    (True, False, "the harness isn't signed in"), (False, None, "isn't installed"),
])
def test_fallback_without_asking_claude_when_it_cannot_run(library, signals, fake_claude, monkeypatch,
                                                           bin_ok, signed_in, why):
    """No claude CLI, or one that isn't signed in: the backlog brief, without starting a run that can only fail."""
    monkeypatch.setattr(claude_cli, "claude_available", lambda: bin_ok)
    monkeypatch.setattr(claude_cli, "auth_status", lambda refresh=False: signed_in)
    job = run_job()
    assert job["status"] == "succeeded", job["error"]
    b = brief.get_brief(DATE)
    assert b.kind == "fallback" and why in b.error and b.items
    assert fake_claude.calls == []


def test_fallback_prefers_papers_not_recently_featured(library, signals, fake_claude):
    _previous_brief("2026-12-07", [(GRPO, "focus", None)])
    fake_claude.queue(ClaudeError("boom"))
    run_job()
    b = brief.get_brief(DATE)
    assert items_by_section(b)["focus"] != [GRPO]


def test_fallback_when_run_not_ok_or_nothing_verifies(library, signals, fake_claude, fake_arxiv):
    fake_claude.queue(agent_run(None, ok=False, error="claude run ended with error_max_turns: ",
                                subtype="error_max_turns"))
    run_job()
    b = brief.get_brief(DATE)
    assert b.kind == "fallback" and "error_max_turns" in b.error

    fake_claude.queue(agent_run(output(item("2612.99999", "Invented"), [], [item("2612.99998", "Also Invented")])))
    run_job({"date": DATE, "force": True})
    b = brief.get_brief(DATE)
    assert b.kind == "fallback" and b.error == "none of the agent's picks could be verified"
    assert b.cost_usd == 0.42


def mark_synced() -> None:
    """Pretend an alphaXiv sync already succeeded (so an empty library doesn't trigger one)."""
    db.conn().execute("INSERT INTO jobs(kind, status, args, created_at, finished_at) "
                      "VALUES ('alphaxiv_sync', 'succeeded', '{}', ?, ?)", (db.now_iso(), db.now_iso()))


def test_brief_fails_when_nothing_to_fall_back_on(signals, fake_claude):
    mark_synced()
    fake_claude.queue(ClaudeError("claude CLI not found"))
    job = run_job()
    assert job["status"] == "failed" and "nothing to fall back on" in job["error"]
    b = brief.get_brief(DATE)
    assert b.status == "failed" and "claude CLI not found" in b.error and b.items == []


def test_nothing_to_base_a_brief_on(no_signals, fake_claude):
    mark_synced()
    job = run_job()
    assert job["status"] == "failed"
    assert fake_claude.calls == []
    assert "nothing to base a brief on" in brief.get_brief(DATE).error


# ------------------------------------------------------------------------------------------------
# Regeneration, stale rows, preconditions
# ------------------------------------------------------------------------------------------------
def test_ready_brief_is_reused_unless_forced(library, signals, fake_claude, fake_arxiv):
    fake_claude.handler = lambda prompt, **kw: agent_run(happy_output())
    first = run_job()
    b1 = brief.get_brief(DATE)
    brief.set_feedback(b1.items[0].id, "up")

    again = run_job()
    assert again["result"]["existing"] is True and again["result"]["brief_id"] == b1.id
    assert len(fake_claude.calls) == 1

    forced = run_job({"date": DATE, "force": True})
    assert forced["status"] == "succeeded" and len(fake_claude.calls) == 2
    b2 = brief.get_brief(DATE)
    assert b2.id == b1.id and b2.job_id == forced["id"] and b1.job_id == first["id"] != forced["id"]
    # the focus is the same paper again: its row (and the thumbs-up) carries over; the rest is new
    assert b2.items[0].id == b1.items[0].id and b2.items[0].feedback == "up"
    assert all(i.feedback is None for i in b2.items[1:])
    c = db.conn()
    assert c.execute("SELECT count(*) FROM briefs").fetchone()[0] == 1            # old row replaced
    assert c.execute("SELECT count(*) FROM brief_items").fetchone()[0] == len(b2.items)  # nothing left behind


def test_force_removes_untouched_suggestions_of_the_replaced_brief(library, signals, fake_claude, fake_arxiv):
    fake_arxiv.add("2612.00001", "A Third New Paper On GRPO", "2026-12-06")
    first = output(item(GRPO, TITLES[GRPO]), [], [item(*NEW_A), item(*NEW_B), item("2612.00001",
                                                                                  "A Third New Paper On GRPO")])
    fake_claude.queue(agent_run(first))
    run_job()
    items = {i.paper.id: i for i in brief.get_brief(DATE).items}
    brief.set_feedback(items[NEW_B[0]].id, "saved")                      # accepted: must survive
    papers.update_paper("2612.00001", PaperPatch(tags=["keep"]))  # touched: must survive
    fake_claude.queue(agent_run(output(item(GRPO, TITLES[GRPO]), [], [item(*NEW_C)])))
    run_job({"date": DATE, "force": True})
    assert papers.get_paper(NEW_A[0]) is None                             # untouched orphan suggestion removed
    assert papers.get_paper(NEW_B[0])["status"] == "to_read"
    assert papers.get_paper("2612.00001")["status"] == "inbox"
    assert papers.get_paper(NEW_C[0])["status"] == "inbox"


def _context_in(prompt: str) -> dict[str, Any]:
    return json.loads(prompt.split("<context>\n", 1)[1].split("\n</context>", 1)[0])


def test_regenerate_keeps_feedback_and_the_papers_the_user_touched(library, signals, fake_claude, fake_arxiv):
    """The owner gives a new paper 👍, a backlog pick 👎 and asks a question about another new paper, then
    regenerates (the agent fails, so a backlog brief is built). The feedback stays a learning signal for the
    regenerated brief, the next interests suggestion and the papers' history; no touched paper is deleted."""
    from research_assist import interests

    fake_claude.queue(agent_run(output(item(GRPO, TITLES[GRPO]), [item(OPD, TITLES[OPD])],
                                       [item(*NEW_A), item(*NEW_B), item(*NEW_C)])))
    run_job()
    items = {i.paper.id: i for i in brief.get_brief(DATE).items}
    brief.set_feedback(items[NEW_A[0]].id, "up")                          # stays in the inbox
    brief.set_feedback(items[OPD].id, "down")
    db.conn().execute("INSERT INTO paper_qa(paper_id, question, answer_md, status, created_at) "
                      "VALUES (?, 'What is new?', 'An answer', 'ready', ?)", (NEW_B[0], db.now_iso()))

    fake_claude.queue(ClaudeError("claude timed out after 1200s"))
    job = run_job({"date": DATE, "force": True})
    assert job["status"] == "succeeded" and job["result"]["kind"] == "fallback"

    # the regenerated brief's own context already knows today's reactions
    assert {(f["id"], f["feedback"]) for f in _context_in(fake_claude.calls[-1]["prompt"])["feedback"]} == {
        (NEW_A[0], "up"), (OPD, "down")}
    assert {(f["id"], f["feedback"]) for f in brief._recent_feedback(brief.parse_date(DATE))} == {
        (NEW_A[0], "up"), (OPD, "down")}
    assert {(fb, title) for fb, title, _ in interests.suggestion_signals()["feedback"]} == {
        ("up", NEW_A[1]), ("down", TITLES[OPD])}

    # touched suggestions survive with their Q&A and events; only the untouched one is cleaned up
    assert papers.get_paper(NEW_A[0])["status"] == "inbox" and _events(NEW_A[0], "feedback") == [(None, "up", "ui")]
    assert papers.get_paper(NEW_B[0])["status"] == "inbox"
    assert db.conn().execute("SELECT count(*) FROM paper_qa WHERE paper_id = ?", (NEW_B[0],)).fetchone()[0] == 1
    assert papers.get_paper(NEW_C[0]) is None
    detail = papers.get_detail(NEW_A[0])
    assert [(m.brief_date, m.section, m.feedback) for m in detail.brief_mentions] == [(DATE, "new", "up")]

    # the brief shows only the regenerated picks; a re-picked paper keeps its reaction on its card
    b = brief.get_brief(DATE)
    assert b.kind == "fallback" and NEW_A[0] not in {i.paper.id for i in b.items}
    assert all(i.feedback == ("down" if i.paper.id == OPD else None) for i in b.items)
    assert brief.list_briefs()[0].item_count == len(b.items)

    # a later regeneration that suggests the 👍'd paper again reuses its row instead of adding a second one
    fake_claude.queue(agent_run(output(item(GRPO, TITLES[GRPO]), [], [item(*NEW_A)])))
    run_job({"date": DATE, "force": True})
    b = brief.get_brief(DATE)
    new = [i for i in b.items if i.section == "new"]
    assert [(i.paper.id, i.feedback) for i in new] == [(NEW_A[0], "up")]
    assert db.conn().execute("SELECT count(*) FROM brief_items WHERE paper_id = ?", (NEW_A[0],)).fetchone()[0] == 1
    assert {(f["id"], f["feedback"]) for f in brief._recent_feedback(brief.parse_date(DATE))} == {
        (NEW_A[0], "up"), (OPD, "down")}


def test_regenerate_keeps_suggestions_with_any_user_event(library, signals, fake_claude, fake_arxiv):
    """A suggestion the user dismissed and then un-dismissed (feedback cleared) is not deleted as untouched."""
    fake_claude.queue(agent_run(output(item(GRPO, TITLES[GRPO]), [], [item(*NEW_A), item(*NEW_B)])))
    run_job()
    items = {i.paper.id: i for i in brief.get_brief(DATE).items}
    brief.set_feedback(items[NEW_A[0]].id, "dismissed")
    brief.set_feedback(items[NEW_A[0]].id, None)
    fake_claude.queue(agent_run(output(item(GRPO, TITLES[GRPO]), [], [])))
    run_job({"date": DATE, "force": True})
    assert papers.get_paper(NEW_A[0])["status"] == "inbox"
    assert papers.get_paper(NEW_B[0]) is None


def test_running_row_visible_during_generation(library, signals, fake_claude, fake_arxiv):
    seen = {}

    def handler(prompt, **kw):
        seen["brief"] = brief.get_brief(DATE)
        return agent_run(happy_output())

    fake_claude.handler = handler
    job = run_job()
    assert seen["brief"].status == "running" and seen["brief"].job_id == job["id"] and seen["brief"].items == []


def test_interrupted_running_brief_reads_as_failed():
    c = db.conn()
    jid = c.execute("INSERT INTO jobs(kind, status, args, created_at) VALUES ('brief', 'failed', '{}', ?)",
                    (db.now_iso(),)).lastrowid
    c.execute("INSERT INTO briefs(date, status, job_id, created_at) VALUES (?, 'running', ?, ?)",
              (DATE, jid, db.now_iso()))
    b = brief.get_brief(DATE)
    assert b.status == "failed" and "interrupted" in b.error
    assert brief.list_briefs()[0].status == "failed"


def test_empty_library_triggers_first_sync_and_seed_errors_are_tolerated(monkeypatch, signals, fake_claude):
    ran = []

    def fake_sync(ctx):
        ran.append(ctx.job_id)
        add(GRPO, TITLES[GRPO], "GRPO policy optimization.")
        return {"papers": 1}

    monkeypatch.setitem(jobs._registry, "alphaxiv_sync", jobs.JobSpec("alphaxiv_sync", fake_sync, "test"))
    monkeypatch.setitem(jobs._kind_locks, "alphaxiv_sync", threading.Lock())
    signals["seeded"] = RuntimeError("seeding needs claude")
    fake_claude.queue(agent_run(output(item(GRPO, TITLES[GRPO]), [], [])))
    job = run_job()
    assert job["status"] == "succeeded", job["error"]
    assert len(ran) == 1 and "syncing alphaXiv first" in job["log"] and "could not seed interests" in job["log"]
    assert items_by_section(brief.get_brief(DATE))["focus"] == [GRPO]

    # a second brief does not sync again (a sync has succeeded)
    fake_claude.queue(agent_run(output(item(GRPO, TITLES[GRPO]), [], [])))
    run_job({"date": "2026-12-09"})
    assert len(ran) == 1


def test_invalid_date_arg_fails_job(fake_claude):
    job = run_job({"date": "12/08/2026"})
    assert job["status"] == "failed" and "invalid date" in job["error"]


# ------------------------------------------------------------------------------------------------
# Feedback
# ------------------------------------------------------------------------------------------------
@pytest.fixture
def ready_brief(library, signals, fake_claude, fake_arxiv):
    fake_claude.queue(agent_run(happy_output()))
    run_job()
    return {i.paper.id: i for i in brief.get_brief(DATE).items}


def _events(pid: str, kind: str) -> list[tuple]:
    return [tuple(r) for r in db.conn().execute(
        "SELECT from_value, to_value, origin FROM paper_events WHERE paper_id = ? AND kind = ? ORDER BY id",
        (pid, kind))]


def _outbox(pid: str) -> list[tuple]:
    return [tuple(r) for r in db.conn().execute(
        "SELECT op, args, status FROM alphaxiv_outbox WHERE paper_id = ? ORDER BY id", (pid,))]


def test_feedback_saved_promotes_inbox_paper_and_pushes(ready_brief):
    it = ready_brief[NEW_A[0]]
    out = brief.set_feedback(it.id, "saved")
    assert out.feedback == "saved" and out.paper.status == "to_read"
    assert _events(NEW_A[0], "feedback") == [(None, "saved", "ui")]
    assert ("inbox", "to_read", "ui") in _events(NEW_A[0], "status")
    assert _outbox(NEW_A[0]) == [("set_status", '{"status":"to_read"}', "pending")]


def test_feedback_dismissed_archives_without_push(ready_brief):
    it = ready_brief[NEW_B[0]]
    out = brief.set_feedback(it.id, "dismissed")
    assert out.paper.status == "archived" and _outbox(NEW_B[0]) == []
    assert ("inbox", "archived", "ui") in _events(NEW_B[0], "status")
    # changing their mind: saved undoes the dismissal and pushes
    out = brief.set_feedback(it.id, "saved")
    assert out.paper.status == "to_read" and _outbox(NEW_B[0])[-1][2] == "pending"
    # and dismissing again archives the saved paper (pushed, superseding the save)
    out = brief.set_feedback(it.id, "dismissed")
    assert out.paper.status == "archived"
    assert [o[1] for o in _outbox(NEW_B[0]) if o[2] == "pending"] == ['{"status":"archived"}']


def test_feedback_clear_after_dismiss_restores_inbox(ready_brief):
    it = ready_brief[NEW_B[0]]
    brief.set_feedback(it.id, "dismissed")
    out = brief.set_feedback(it.id, None)
    assert out.feedback is None and out.paper.status == "inbox"
    assert _events(NEW_B[0], "feedback") == [(None, "dismissed", "ui"), ("dismissed", None, "ui")]


def test_feedback_up_down_only_recorded(ready_brief):
    it = ready_brief[GRPO]
    assert brief.set_feedback(it.id, "up").paper.status == "to_read"
    assert brief.set_feedback(it.id, "up").feedback == "up"          # repeat: no new event
    assert brief.set_feedback(it.id, "down").feedback == "down"
    assert _events(GRPO, "feedback") == [(None, "up", "ui"), ("up", "down", "ui")]
    assert _outbox(GRPO) == []
    # 'saved' on a library paper records the signal but doesn't change the status
    assert brief.set_feedback(it.id, "saved").paper.status == "to_read"
    assert db.conn().execute("SELECT feedback_at FROM brief_items WHERE id = ?", (it.id,)).fetchone()[0]


def test_feedback_errors(ready_brief):
    with pytest.raises(LookupError):
        brief.set_feedback(999_999, "up")
    with pytest.raises(ValueError):
        brief.set_feedback(ready_brief[GRPO].id, "meh")  # type: ignore[arg-type]


# ------------------------------------------------------------------------------------------------
# Rendering and parsing helpers
# ------------------------------------------------------------------------------------------------
def test_render_markdown(ready_brief):
    md = brief.render_markdown(brief.get_brief(DATE))
    assert md.startswith("# Variance reduction everywhere")
    assert "*Tuesday, December 8, 2026*" in md
    for heading in ("## Focus", "## Quick reads", "## New this week", "## Nudges"):
        assert heading in md
    assert md.index("## Focus") < md.index("## Quick reads") < md.index("## New this week")
    assert f"### [{NEW_A[1]}](https://www.alphaxiv.org/abs/{NEW_A[0]})" in md
    assert "- Halves gradient variance" in md and "Connects to: Policy optimisation" in md
    assert "~60 min" in md and "Ada Author" in md


def test_papers_in_tool_text(fixture_text):
    found = brief.papers_in_tool_text(fixture_text("discover_papers.txt"))
    assert len(found) >= 30
    a = found["2612.08461"]
    assert a["title"] == NEW_A[1] and a["published_date"] == "2026-12-05" and a["orgs"][0] == "Rutgers University"


def test_progress_descriptions():
    class Ctx:
        def __init__(self):
            self.lines = []

        def progress(self, msg):
            self.lines.append(msg)

    ctx = Ctx()
    p = brief._AgentProgress(ctx, {"2501.12948": "DeepSeek-R1"})
    tool = claude_cli.alphaxiv_tool
    assert p.describe(tool("get_paper_content"), {"url": "https://arxiv.org/abs/2501.12948v2"}) == "reading DeepSeek-R1"
    assert p.describe(tool("get_for_you_feed"), {"limit": 40}) == "checking your alphaXiv For You feed"
    assert p.describe(tool("get_researcher_papers"), {"researchers": ["A", "B"]}) == "recent papers by A, B"
    assert p.describe(tool("discover_papers"), {"keywords": ["GRPO", "DAPO"]}) == "searching alphaXiv: GRPO, DAPO"
    assert p.describe("StructuredOutput", {}) == "writing the brief"
    p({"type": "assistant", "message": {"content": [{"type": "text", "text": "thinking"}]}})
    assert ctx.lines == []


# ------------------------------------------------------------------------------------------------
# Research projects in the context
# ------------------------------------------------------------------------------------------------
@pytest.fixture
def research_projects(monkeypatch):
    """Three projects: one active with a repo and 25 papers, one paused, one hidden from the brief."""
    from research_assist import bibtex, projects
    from research_assist.models import ProjectCreate, ProjectPatch

    monkeypatch.setattr(bibtex, "submit_fill", lambda *a, **kw: None)
    db.conn().execute(
        "INSERT INTO github_projects(full_name, html_url, summary, keywords, updated_at, included) VALUES "
        "('me/stale-rollouts', 'https://github.com/me/stale-rollouts', 'Off-policy correction for stale rollouts', "
        "'[]', ?, 1)", (db.now_iso(),))
    main = projects.create_project(ProjectCreate(
        name="Stale Rollout Correction", repos=["me/stale-rollouts"],
        description="Importance-weighted corrections for asynchronous RL with stale rollouts. " * 15))
    ids = [add(f"2505.{n:05d}", f"Asynchronous RL paper {n}", "off-policy importance weighting") for n in range(25)]
    projects.add_papers(main.id, ids[:10], role="cite")
    projects.add_papers(main.id, ids[10:], role="related")
    paused = projects.create_project(ProjectCreate(name="Paused Idea", status="paused"))
    hidden = projects.create_project(ProjectCreate(name="Hidden Project", description="not for the brief"))
    projects.update_project(hidden.id, ProjectPatch(use_in_brief=False))
    return {"main": main.id, "paused": paused.id, "hidden": hidden.id, "papers": ids}


def test_build_context_includes_research_projects(library, signals, research_projects, monkeypatch):
    seen: dict[str, Any] = {}
    real = search.rank_by_profile

    def spy(profile, **kw):
        seen["profile"] = profile
        return real(profile, **kw)

    monkeypatch.setattr(search, "rank_by_profile", spy)
    ctx = brief.build_context(DATE)
    json.dumps(ctx)
    assert [p["name"] for p in ctx["projects"]] == ["Stale Rollout Correction"]   # paused / hidden left out
    p = ctx["projects"][0]
    assert len(p["description"]) <= brief.PROJECT_DESCRIPTION_CHARS and p["description"].endswith("…")
    assert p["repos"] == [{"name": "me/stale-rollouts", "summary": "Off-policy correction for stale rollouts"}]
    assert len(p["recent_papers"]) == brief.PROJECT_TITLES
    assert p["recent_papers"][0] == "Asynchronous RL paper 24"                   # newest first
    assert set(p["recent_papers"]) <= {f"Asynchronous RL paper {n}" for n in range(25)}

    weights = [w for _, w in seen["profile"]]
    assert weights == [0.9, 0.7, 0.4, 0.6, brief.PROJECT_WEIGHT]
    text = seen["profile"][-1][0]
    assert text.startswith("Stale Rollout Correction. Importance-weighted") and "Off-policy correction" in text
    assert "Asynchronous RL paper 24" in text

    assert "Stale Rollout Correction" in brief.build_prompt(ctx)


def test_prompt_describes_projects_and_connects_to(library, signals, research_projects, fake_claude, fake_arxiv):
    fake_claude.queue(agent_run(happy_output()))
    run_job()
    prompt = fake_claude.calls[0]["prompt"]
    assert "Stale Rollout Correction" in prompt                                 # the context is embedded
    assert "- projects: their research projects" in prompt
    assert "connects_to: research project names, interest labels and/or repo names" in prompt
    assert "include that project's name" in prompt
    assert "research project names" in brief._ITEM_SCHEMA["properties"]["connects_to"]["description"]


def test_projects_alone_are_enough_for_a_brief(no_signals, research_projects, fake_claude, fake_arxiv):
    ctx = brief.build_context(DATE)
    assert ctx["interests"] == [] and ctx["github"] is None and ctx["projects"]
    prof = brief._profile(ctx["interests"], ctx["github"], ctx["projects"])
    assert [w for _, w in prof] == [brief.PROJECT_WEIGHT]


def test_projects_module_failure_is_tolerated(library, signals, monkeypatch):
    from research_assist import projects

    monkeypatch.setattr(projects, "brief_projects", lambda **kw: (_ for _ in ()).throw(RuntimeError("db busy")))
    assert brief.build_context(DATE)["projects"] == []


def test_size_budget_holds_with_projects(signals, monkeypatch):
    from research_assist import projects

    big = [{"id": n, "name": f"Project {n}", "description": "goal " * 400,
            "repos": [{"name": f"me/repo{n}", "summary": "summary " * 100}],
            "paper_titles": [f"A long paper title about reinforcement learning number {k}" * 2 for k in range(20)]}
           for n in range(12)]
    monkeypatch.setattr(projects, "brief_projects", lambda **kw: big)
    long_abstract = "reinforcement learning policy optimization " * 80
    for n in range(300):
        add(f"2504.{n:05d}", f"GRPO variant number {n} for reasoning", long_abstract, priority=2 if n % 2 else 0)
    ctx = brief.build_context(DATE)
    size = len(json.dumps(ctx, ensure_ascii=False, separators=(",", ":")).encode())
    assert size <= brief.CONTEXT_BUDGET
    assert len(ctx["projects"]) == brief.MAX_PROJECTS
    assert all(len(p["description"]) <= brief.PROJECT_DESCRIPTION_CHARS for p in ctx["projects"])
