"""mcp_server.py: the /mcp endpoint (mount + auth) and each tool, through a real MCP client in-process."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from mcp import Client

from research_assist import (
    alphaxiv,
    annotations,
    arxiv,
    db,
    documents,
    embeddings,
    fulltext,
    jobs,
    mcp_server,
    papers,
    passages,
    projects,
)
from research_assist.claude_cli import ALPHAXIV_PREFIX, ClaudeRun, ToolCall
from research_assist.models import DiscoverResult, DocumentCreate, PaperPatch

MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(autouse=True)
def hermetic(monkeypatch, fake_claude):
    """No alphaXiv pushes, Zotero notifications or embedding model from here; keyword search only."""
    pushes: list[str] = []
    monkeypatch.setattr(papers, "submit_outbox", lambda: pushes.append("outbox"))
    monkeypatch.setattr(projects, "_notify_zotero", lambda *a, **k: None)
    embeddings.set_backend(embeddings.hashed_bow_embed, embeddings.hashed_bow_embed)
    yield pushes
    embeddings.reset_backend()


def call(name: str, args: dict[str, Any] | None = None) -> Any:
    """Call a tool on a fresh server; returns structured content (a str tool's text), or raises on error."""
    result = call_raw(name, args)
    if result.is_error:
        raise AssertionError(result.content[0].text)
    sc = result.structured_content
    return sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else sc


def call_raw(name: str, args: dict[str, Any] | None = None) -> Any:
    async def go() -> Any:
        async with Client(mcp_server.build_server()) as c:
            return await c.call_tool(name, args or {})

    return asyncio.run(go())


def error_text(name: str, args: dict[str, Any] | None = None) -> str:
    result = call_raw(name, args)
    assert result.is_error, result
    return result.content[0].text


def add(pid: str, title: str, *, status: str = "to_read", abstract: str = "", **extra: Any) -> str:
    fields = {"arxiv_id": pid, "title": title, "abstract": abstract, "authors": ["Ann Lee", "Bo Chen"],
              "published_date": "2025-01-05", "source": "manual", **extra}
    return papers.upsert_paper(fields, origin="test", status=status)[0]


def meta(aid: str, title: str = "Fetched paper") -> arxiv.ArxivMeta:
    return arxiv.ArxivMeta(arxiv_id=aid, title=title, authors=["Ada Lovelace"], abstract=f"Abstract {aid}",
                           published_date="2026-11-01", updated_date="2026-11-02", categories=["cs.LG"])


@pytest.fixture
def library() -> list[str]:
    return [
        add("2501.00001", "Group relative policy optimization for reasoning", abstract="We study GRPO for math.",
            tags=["rl"], priority=2),
        add("2501.00002", "Scaling laws for data mixtures", abstract="Pretraining only."),
        add("2501.00003", "On-policy distillation", abstract="Student samples, teacher scores.", status="reading"),
        add("2501.00004", "A suggested paper about reasoning", status="inbox"),
    ]


# ------------------------------------------------------------------------------------------------
# HTTP endpoint
# ------------------------------------------------------------------------------------------------
def test_http_endpoint_lists_tools(client):
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
    r = client.post("/mcp", headers=MCP_HEADERS, json=init)
    assert r.status_code == 200, r.text
    assert r.json()["result"]["serverInfo"]["name"] == "research-assist"
    assert "search_library" in r.json()["result"]["instructions"]
    r = client.post("/mcp", headers={**MCP_HEADERS, "MCP-Protocol-Version": "2025-06-18"},
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert names == {
        "search_library", "get_paper", "list_projects", "get_project", "suggest_for_project", "get_bibtex",
        "get_reading_brief", "discover_papers", "get_paper_overview", "ask_paper", "add_paper", "add_to_project",
        "update_paper", "create_project", "get_research_profile", "search_everything", "search_passages",
        "read_paper", "list_documents", "read_document", "save_note",
    }
    # each call is independent (stateless): no session id is needed or handed out
    assert "mcp-session-id" not in r.headers


def test_http_endpoint_behind_auth_checks(client):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    r = client.post("/mcp", headers={**MCP_HEADERS, "Origin": "https://evil.example"}, json=body)
    assert r.status_code == 403
    r = client.post("/mcp", headers={**MCP_HEADERS, "Host": "evil.example"}, json=body)
    assert r.status_code == 421
    assert r.headers["x-frame-options"] == "DENY"


# ------------------------------------------------------------------------------------------------
# Library reads
# ------------------------------------------------------------------------------------------------
def test_search_library_keyword_and_filters(library):
    out = call("search_library", {"query": "GRPO", "mode": "keyword"})
    assert out["total"] == 1
    hit = out["results"][0]
    assert hit["id"] == "2501.00001" and hit["tags"] == ["rl"] and hit["priority"] == 2
    assert hit["authors"] == "Ann Lee, Bo Chen" and "**" in hit["match"] and "<mark>" not in hit["match"]
    # default status set hides inbox; "all" and explicit lists include it
    assert call("search_library", {"query": "reasoning", "mode": "keyword"})["total"] == 1
    assert call("search_library", {"query": "reasoning", "mode": "keyword", "status": "all"})["total"] == 2
    assert call("search_library", {"status": "reading"})["results"][0]["id"] == "2501.00003"
    assert "invalid status" in error_text("search_library", {"status": "nope"})


def test_search_library_trims_abstracts(library):
    add("2501.00009", "Long abstract paper", abstract="word " * 500)
    hit = call("search_library", {"query": "long abstract", "mode": "keyword"})["results"][0]
    assert len(hit["abstract"]) <= mcp_server.LIST_ABSTRACT_CHARS and hit["abstract"].endswith("…")


def test_get_paper_details_and_unknown(library):
    papers.update_paper("2501.00001", PaperPatch(notes="my notes"))
    out = call("get_paper", {"paper": "https://arxiv.org/abs/2501.00001v2"})
    assert out["id"] == "2501.00001" and out["notes"] == "my notes" and out["abstract"] == "We study GRPO for math."
    assert out["overview_cached"] is False and out["projects"] == []
    assert "search_library" in error_text("get_paper", {"paper": "2599.99999"})


def test_get_paper_lists_answered_questions(library):
    db.conn().execute("INSERT INTO paper_qa(paper_id, question, answer_md, status, created_at) "
                      "VALUES ('2501.00001', 'Which reward?', 'Verifiable.', 'ready', ?)", (db.now_iso(),))
    out = call("get_paper", {"paper": "2501.00001"})
    assert out["questions_answered"] == [{"question": "Which reward?", "answer": "Verifiable."}]


# ------------------------------------------------------------------------------------------------
# Projects & BibTeX
# ------------------------------------------------------------------------------------------------
def test_project_lookup_by_id_slug_name_and_repo(library):
    made = call("create_project", {"name": "RL for Reasoning", "description": "GRPO etc.",
                                   "repos": ["https://github.com/someone/rl-repo.git"]})
    assert made["slug"] == "rl-for-reasoning" and made["repos"] == ["someone/rl-repo"]
    for ref in (str(made["id"]), "rl-for-reasoning", "rl for reasoning", "someone/rl-repo",
                "git@github.com:someone/rl-repo.git"):
        assert call("get_project", {"project": ref})["id"] == made["id"], ref
    listed = call("list_projects")["projects"]
    assert listed[0]["repos"] == ["someone/rl-repo"] and listed[0]["papers"] == 0
    msg = error_text("get_project", {"project": "other/repo"})
    assert "no project is linked to the repo other/repo" in msg and "RL for Reasoning" in msg


def test_add_to_project_cite_keys_and_bibtex(library, monkeypatch):
    monkeypatch.setattr(arxiv, "fetch_metadata", lambda ids: {i: meta(i, "Brand new work") for i in ids})
    pid = call("create_project", {"name": "Proj"})["id"]
    out = call("add_to_project", {"project": "proj", "refs": ["2501.00001", "2502.11111", "not a reference at all"],
                                  "role": "cite", "note": "baseline"})
    assert out["new_to_library"] == ["2502.11111"]
    assert set(out["cite_keys"]) == {"2501.00001", "2502.11111"} and all(out["cite_keys"].values())
    assert out["unresolved"] and out["unresolved"][0]["ref"] == "not a reference at all"
    assert papers.get_paper("2502.11111")["status"] == "to_read"

    proj = call("get_project", {"project": pid})      # an int id, as list_projects returns it
    assert [p["id"] for p in proj["cite"]] and all(p["note"] == "baseline" for p in proj["cite"])
    assert "abstract" not in proj["cite"][0]
    assert "abstract" in call("get_project", {"project": pid, "include_abstracts": True})["cite"][0]

    bib = call("get_bibtex", {"project": "proj"})
    assert bib.startswith("@comment{") and out["cite_keys"]["2501.00001"] in bib
    one = call("get_bibtex", {"paper_ids": ["2501.00002"]})
    assert "Scaling laws" in one and "Group relative" not in one
    assert "give paper_ids or a project" in error_text("get_bibtex")


def test_add_to_project_moves_existing_member_to_new_role(library):
    call("create_project", {"name": "Proj"})
    call("add_to_project", {"project": "proj", "refs": ["2501.00002"], "role": "cite"})
    call("add_to_project", {"project": "proj", "refs": ["2501.00002"], "role": "related"})
    proj = call("get_project", {"project": "proj"})
    assert proj["cite"] == [] and [p["id"] for p in proj["related"]] == ["2501.00002"]


# ------------------------------------------------------------------------------------------------
# Writes
# ------------------------------------------------------------------------------------------------
def test_add_paper_new_with_project(monkeypatch, hermetic):
    monkeypatch.setattr(arxiv, "fetch_metadata", lambda ids: {i: meta(i) for i in ids})
    call("create_project", {"name": "Proj"})
    out = call("add_paper", {"ref": "https://alphaxiv.org/abs/2503.12345", "tags": ["Agents"], "project": "proj",
                             "role": "cite", "note": "why it matters"})
    assert out["created"] is True and out["paper"]["id"] == "2503.12345" and out["paper"]["tags"] == ["agents"]
    assert out["project"]["role"] == "cite" and out["project"]["cite_keys"]["2503.12345"]
    events = papers.get_detail("2503.12345").events
    assert events and all(e.origin == "mcp" for e in events if e.kind == "status")
    # two-way sync is on by default: the addition is queued for alphaXiv
    assert db.conn().execute("SELECT count(*) FROM alphaxiv_outbox WHERE paper_id = '2503.12345'").fetchone()[0] == 1
    again = call("add_paper", {"ref": "2503.12345"})
    assert again["created"] is False


def test_add_paper_bad_reference_reaches_agent():
    assert "arXiv" in error_text("add_paper", {"ref": "https://example.com/some-blog"})


def test_update_paper_status_tags_and_note(library):
    papers.update_paper("2501.00001", PaperPatch(notes="keep me"), origin="test")
    out = call("update_paper", {"paper": "2501.00001", "status": "done", "add_tags": ["Read"], "remove_tags": ["rl"],
                                "append_note": "Agent: the ablation in §5 is the key result."})
    assert out["paper"]["status"] == "done" and out["paper"]["tags"] == ["read"]
    assert out["notes"] == "keep me\n\nAgent: the ablation in §5 is the key result."
    row = papers.get_detail("2501.00001")
    assert row.finished_at and {e.origin for e in row.events if e.kind in ("status", "tags")} == {"mcp"}
    assert db.conn().execute(
        "SELECT count(*) FROM alphaxiv_outbox WHERE paper_id = '2501.00001' AND op = 'set_status'").fetchone()[0] == 1
    assert "nothing to change" in error_text("update_paper", {"paper": "2501.00001"})
    assert "priority must be 0-3" in error_text("update_paper", {"paper": "2501.00001", "priority": 7})


# ------------------------------------------------------------------------------------------------
# alphaXiv
# ------------------------------------------------------------------------------------------------
def test_discover_marks_library_papers(library, monkeypatch):
    seen: dict[str, Any] = {}

    def fake(q, keywords, prioritize, **kw):
        seen.update(q=q, keywords=keywords, prioritize=prioritize, **kw)
        return [
            DiscoverResult(arxiv_id="2501.00001", paper_id="2501.00001", title="In lib", url="u1",
                           in_library=True, status="to_read", authors=["A"] * 9, orgs=["X"]),
            DiscoverResult(arxiv_id="2509.00001", paper_id="2509.00001", title="New", url="u2", snippet="s"),
        ], False

    monkeypatch.setattr(alphaxiv, "discover_cached", fake)
    out = call("discover_papers", {"query": "grpo variants", "prioritize": "recency"})
    assert seen["slot_wait_s"] == mcp_server.CLAUDE_SLOT_WAIT_S and seen["prioritize"] == "recency"
    first, second = out["results"]
    assert first["in_library"] is True and first["status"] == "to_read" and first["authors"].endswith("et al.")
    assert second["in_library"] is False and "status" not in second and "orgs" not in second


def test_discover_busy_is_a_readable_error(monkeypatch):
    def busy(*a, **k):
        raise alphaxiv.AlphaxivBusy("claude is busy: 2 runs are already in progress")

    monkeypatch.setattr(alphaxiv, "discover_cached", busy)
    assert "Try again in a minute" in error_text("discover_papers", {"query": "anything"})


def test_overview_of_paper_outside_library_creates_hidden_row(monkeypatch):
    monkeypatch.setattr(arxiv, "fetch_metadata", lambda ids: {i: meta(i) for i in ids})
    monkeypatch.setattr(alphaxiv, "call_tool", lambda name, args, **kw: "# Report\n\nBody text. " * 20)
    text = call("get_paper_overview", {"paper": "2504.00001"})
    assert text.startswith("# Report")
    row = papers.get_paper("2504.00001")
    assert row["status"] == "inbox" and row["overview"]      # cached, but not added to the library
    assert "not an arXiv id" in error_text("get_paper_overview", {"paper": "no such thing"})


def test_ask_paper_waits_for_the_answer(library, fake_claude):
    read = ToolCall(id="r1", name=ALPHAXIV_PREFIX + "answer_pdf_queries", input={"paper": "2501.00001", "queries": ["q"]},
                    result_text='<paper id="2501.00001"><page num="2">reward</page></paper>', is_error=False)
    fake_claude.queue(ClaudeRun(ok=True, structured={"answer_md": "They use a verifiable reward."}, tool_calls=[read],
                                mcp_status={"claude.ai Alphaxiv": "connected"}))
    out = call("ask_paper", {"paper": "2501.00001", "question": "Which reward do they use?"})
    assert out == {"status": "ready", "paper": "2501.00001", "answer": "They use a verifiable reward."}
    assert call("get_paper", {"paper": "2501.00001"})["questions_answered"][0]["answer"] == "They use a verifiable reward."


def test_ask_paper_returns_running_after_wait(library, monkeypatch):
    monkeypatch.setattr(jobs, "submit", lambda *a, **k: 1)       # the job never finishes
    monkeypatch.setattr(mcp_server, "ASK_POLL_S", 0.05)
    out = call("ask_paper", {"paper": "2501.00001", "question": "Why?", "wait_seconds": 5})
    assert out["status"] == "running" and "get_paper" in out["note"]


def test_reading_brief_missing_says_so():
    assert "no brief for 2026-01-02" in error_text("get_reading_brief", {"date": "2026-01-02"})
    assert "expected YYYY-MM-DD" in error_text("get_reading_brief", {"date": "tomorrow"})


# ------------------------------------------------------------------------------------------------
# The research hub: profile, search everything, passages, full text, documents, notes
# ------------------------------------------------------------------------------------------------
PAGES = [
    "Introduction. Group relative policy optimization drops the value network.",
    "Method. The advantage is the reward minus the group mean, divided by the group standard deviation.",
    "Results. Entropy collapse appears after two thousand steps unless the clip ratio is raised.",
]


def test_get_research_profile(library):
    pid = call("create_project", {"name": "Thesis"})["id"]
    documents.create_note(DocumentCreate(title="Weekly log", body="tried 16 rollouts", project_id=pid))
    out = call("get_research_profile")
    assert out["library"]["by_status"] == {"to_read": 2, "reading": 1, "inbox": 1}
    assert [p["title"] for p in out["reading_now"]] == ["On-policy distillation"]
    assert [p["name"] for p in out["projects"]] == ["Thesis"]
    assert [n["title"] for n in out["recent_notes"]] == ["Weekly log"]
    assert out["document_sources"] == [] and "current_work" in out and "interests" in out


def test_search_everything_and_passages(library):
    passages.replace_paper_chunks("2501.00001", PAGES)
    note = documents.create_note(DocumentCreate(title="Entropy notes", body="Entropy collapse: raise the clip."))
    out = call("search_everything", {"query": "entropy collapse"})
    assert {p.get("paper") or p.get("document") for p in out["passages"]} == {"2501.00001", note.id}
    paper_hit = next(p for p in out["passages"] if p.get("paper"))
    assert paper_hit["page"] == 3 and paper_hit["title"].startswith("Group relative")
    assert [d["id"] for d in out["documents"]] == [note.id]
    assert "query is empty" in error_text("search_everything", {"query": "  "})

    only_docs = call("search_passages", {"query": "entropy", "kind": "document"})
    assert [p["document"] for p in only_docs["passages"]] == [note.id]
    in_paper = call("search_passages", {"query": "advantage group mean", "paper": "arXiv:2501.00001"})
    assert in_paper["passages"][0]["page"] == 2
    assert "2999.00001" in error_text("search_passages", {"query": "x", "paper": "2999.00001"})


def test_read_paper_fetches_once_and_pages(library, monkeypatch):
    fetched: list[tuple[str, bool]] = []

    def fake_fetch(pid: str, *, force: bool = False):
        fetched.append((pid, force))
        return fulltext._store(pid, "arxiv", PAGES)

    monkeypatch.setattr(fulltext, "fetch_one", fake_fetch)
    out = call("read_paper", {"paper": "2501.00001"})
    assert out["total_pages"] == 3 and [p["page"] for p in out["pages"]] == [1, 2, 3]
    assert out["pages"][1]["text"] == PAGES[1] and "more" not in out
    assert call("read_paper", {"paper": "2501.00001", "pages": "2-"})["pages"][0]["page"] == 2
    assert [p["page"] for p in call("read_paper", {"paper": "2501.00001", "pages": "3"})["pages"]] == [3]
    assert fetched == [("2501.00001", False)]                         # indexed once, then read locally

    monkeypatch.setattr(mcp_server, "READ_MAX_CHARS", len(PAGES[0]) + 5)
    part = call("read_paper", {"paper": "2501.00001"})
    assert [p["page"] for p in part["pages"]] == [1] and 'pages="2-"' in part["more"]
    assert "invalid pages" in error_text("read_paper", {"paper": "2501.00001", "pages": "x-y"})


def test_read_paper_without_text(library, monkeypatch):
    def failing(pid: str, *, force: bool = False):
        fulltext._record_failure(pid, "failed", "arxiv", "arXiv returned 404")
        return fulltext.text_info(pid)

    monkeypatch.setattr(fulltext, "fetch_one", failing)
    msg = error_text("read_paper", {"paper": "2501.00002"})
    assert "no full text" in msg and "404" in msg and "get_paper_overview" in msg


def test_get_paper_includes_highlights_text_and_documents(library):
    with db.transaction() as c:
        annotations.upsert(c, "2501.00001", "zotero", "ZK1", kind="highlight", text="drops the critic",
                           comment="key idea", color="#ffd400", location="p. 2", created_at=None, updated_at=None)
    fulltext._store("2501.00001", "arxiv", PAGES)
    note = documents.create_note(DocumentCreate(title="GRPO notes", paper_ids=["2501.00001"]))
    out = call("get_paper", {"paper": "2501.00001"})
    assert out["highlights_and_notes"] == [{"source": "zotero", "kind": "highlight", "where": "p. 2",
                                            "text": "drops the critic", "comment": "key idea", "color": "#ffd400"}]
    assert out["full_text"] == {"status": "ready", "pages": 3}
    assert out["documents"] == [{"id": note.id, "kind": "note", "title": "GRPO notes", "relation": "about"}]
    assert call("get_paper", {"paper": "2501.00002"})["full_text"]["status"].startswith("not fetched")


def test_save_note_create_append_replace(library):
    proj = call("create_project", {"name": "Thesis"})
    made = call("save_note", {"title": "Lit review", "body": "GRPO vs PPO.", "project": "thesis",
                              "paper_ids": ["2501.00001"]})
    assert made["created"] is True and made["project"] == "Thesis" and made["papers"] == ["2501.00001"]
    doc = documents.require(made["document_id"])
    assert doc.origin == "mcp" and doc.project.id == proj["id"]

    call("save_note", {"document_id": doc.id, "body": "Also DPO.", "append": True, "paper_ids": ["2501.00003"]})
    doc = documents.require(doc.id)
    assert doc.body == "GRPO vs PPO.\n\nAlso DPO." and sorted(p.paper.id for p in doc.papers) == [
        "2501.00001", "2501.00003"]
    call("save_note", {"document_id": doc.id, "body": "Rewritten."})
    assert documents.require(doc.id).body == "Rewritten." and documents.require(doc.id).title == "Lit review"

    assert "needs a title" in error_text("save_note", {"body": "x"})
    assert "2999.00001" in error_text("save_note", {"title": "t", "body": "x", "paper_ids": ["2999.00001"]})
    synced, _ = documents.upsert_synced(kind="zotero_note", source_id=None, external_id="ZN1", title="Z",
                                        body="from zotero", origin="zotero")
    assert "read-only" in error_text("save_note", {"document_id": synced, "body": "edit"})


def test_list_and_read_documents(library, monkeypatch):
    a = documents.create_note(DocumentCreate(title="Rollout budgets", body="x" * 50))
    documents.create_note(DocumentCreate(title="Other", body="unrelated", paper_ids=["2501.00002"]))
    out = call("list_documents", {"query": "rollout"})
    assert out["total"] == 1 and out["documents"][0]["id"] == a.id and out["documents"][0]["excerpt"]
    assert call("list_documents", {"paper": "2501.00002"})["documents"][0]["title"] == "Other"
    assert call("list_documents", {"kind": "latex"})["total"] == 0

    monkeypatch.setattr(mcp_server, "READ_MAX_CHARS", 30)
    first = call("read_document", {"document_id": a.id})
    assert first["body"] == "x" * 30 and "offset=30" in first["more"] and first["editable"] is True
    rest = call("read_document", {"document_id": a.id, "offset": 30})
    assert rest["body"] == "x" * 20 and "more" not in rest
    assert "not found" in error_text("read_document", {"document_id": 999})
