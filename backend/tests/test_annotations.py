"""annotations.py: Zotero note HTML, alphaXiv notes parsing and the alphaxiv_notes_sync job.

alphaXiv is never called: alphaxiv.call_tool / call_tools are replaced by a scripted fake.
"""

from __future__ import annotations

from typing import Any

import pytest

from research_assist import alphaxiv, annotations, arxiv, db, jobs, papers, search
from research_assist.claude_cli import ALPHAXIV_PREFIX, ToolCall

NOTES_2501 = """The user's notes on [ID=2501.12948].

Notes: Compare with the R1-Zero ablation.
Second line of the freeform notes.

Highlights, oldest first:
- (PDF page 4, v2, #FFD70040, 2026-09-08) "pure RL without SFT elicits reasoning"
  Note: the central claim
  continued here
- (abstract, #8EC5FF40, 2026-09-09) "We introduce DeepSeek-R1"
- (PDF page 12, v2, 2026-09-10) “distillation beats RL for small models”
"""

LIST_PAGE = """Papers you annotated (page 1):
1. [ID=2501.12948] **DeepSeek-R1: Incentivizing Reasoning**: 3 highlights, last annotated 2026-09-10
2. [ID=2402.03300] **DeepSeekMath**: 1 highlight, last annotated 2026-08-01
3. [ID=private-abc123] **My uploaded draft**: 1 highlight, last annotated 2026-07-01
"""


# ------------------------------------------------------------------------------------------------
# Zotero note HTML
# ------------------------------------------------------------------------------------------------
def test_html_to_text_markdown():
    html = ("<div data-schema-version='9'><h2>Method&nbsp;notes</h2><p>Uses <strong>GRPO</strong> and "
            "<em>no</em> critic.<br>See <a href='https://arxiv.org/abs/2402.03300'>the paper</a> and "
            "<a href='zotero://select/library/items/X'>this</a>.</p><ul><li>one</li><li>two</li></ul>"
            "<blockquote>quoted</blockquote></div>")
    assert annotations.html_to_text(html) == (
        "## Method notes\n\nUses **GRPO** and *no* critic.\nSee the paper (https://arxiv.org/abs/2402.03300) "
        "and this.\n\n- one\n- two\n\n> quoted"
    )
    assert annotations.html_to_text("") == ""
    assert annotations.html_to_text("plain &amp; simple") == "plain & simple"


def test_note_title():
    assert annotations.note_title("## Method notes\n\nbody") == "Method notes"
    assert annotations.note_title("   \n") == "Untitled note"
    assert annotations.note_title("x" * 200, limit=10) == "x" * 9 + "…"


# ------------------------------------------------------------------------------------------------
# alphaXiv text formats
# ------------------------------------------------------------------------------------------------
def test_parse_annotated_list():
    assert annotations.parse_annotated_list(LIST_PAGE) == [
        {"paper": "2501.12948", "title": "DeepSeek-R1: Incentivizing Reasoning", "last_annotated": "2026-09-10"},
        {"paper": "2402.03300", "title": "DeepSeekMath", "last_annotated": "2026-08-01"},
        {"paper": "private-abc123", "title": "My uploaded draft", "last_annotated": "2026-07-01"},
    ]
    assert annotations.parse_annotated_list("You have not annotated any papers.") == []


def test_parse_alphaxiv_notes():
    items = annotations.parse_alphaxiv_notes("2501.12948", NOTES_2501)
    assert [(i["kind"], i["text"], i["comment"], i["location"], i["color"], i["created_at"]) for i in items] == [
        ("note", "Compare with the R1-Zero ablation.\nSecond line of the freeform notes.", "", None, None, None),
        ("highlight", "pure RL without SFT elicits reasoning", "the central claim\ncontinued here", "p. 4",
         "#FFD70040", "2026-09-08"),
        ("highlight", "We introduce DeepSeek-R1", "", "abstract", "#8EC5FF40", "2026-09-09"),
        ("highlight", "distillation beats RL for small models", "", "p. 12", None, "2026-09-10"),
    ]
    ids = [i["external_id"] for i in items]
    assert len(set(ids)) == 4 and all(i.startswith("2501.12948:") for i in ids)
    # ids are stable across runs, so a re-sync updates instead of duplicating
    assert [i["external_id"] for i in annotations.parse_alphaxiv_notes("2501.12948", NOTES_2501)] == ids
    assert annotations.parse_alphaxiv_notes("2501.12948", "The user's notes on [ID=2501.12948].\n") == []


# ------------------------------------------------------------------------------------------------
# alphaxiv_notes_sync
# ------------------------------------------------------------------------------------------------
class FakeAlphaxiv:
    def __init__(self) -> None:
        self.listing = LIST_PAGE
        self.notes: dict[str, str | Exception] = {"2501.12948": NOTES_2501, "2402.03300": (
            "The user's notes on [ID=2402.03300].\n\nHighlights, oldest first:\n"
            "- (PDF page 2, v1, 2026-08-01) \"GRPO estimates the baseline from group scores\"\n")}
        self.note_calls: list[str] = []

    def call_tool(self, name: str, args: dict[str, Any], **kw: Any) -> str:
        assert name == "list_annotated_papers"
        return self.listing if args.get("page", 1) == 1 else ""

    def call_tools(self, calls: list[tuple[str, dict[str, Any]]], **kw: Any) -> list[ToolCall]:
        assert kw.get("strict") is False
        out = []
        for i, (name, args) in enumerate(calls):
            assert name == "get_paper_notes"
            ref = args["paper_id_or_url"]
            self.note_calls.append(ref)
            body = self.notes.get(ref, f"The user's notes on [ID={ref}].\n")
            out.append(ToolCall(id=str(i), name=ALPHAXIV_PREFIX + name, input=args,
                                result_text=str(body), is_error=isinstance(body, Exception)))
        return out


@pytest.fixture
def ax(monkeypatch) -> FakeAlphaxiv:
    fake = FakeAlphaxiv()
    monkeypatch.setattr(alphaxiv, "call_tool", fake.call_tool)
    monkeypatch.setattr(alphaxiv, "call_tools", fake.call_tools)
    monkeypatch.setattr(arxiv, "fetch_metadata", lambda ids: {})
    return fake


def run_sync() -> dict[str, Any]:
    job = jobs.get_job(jobs.submit("alphaxiv_notes_sync", trigger="manual"))
    assert job is not None and job["status"] == "succeeded", (job["error"], job["log"])
    return job["result"]


def add(pid: str, title: str) -> str:
    return papers.upsert_paper({"arxiv_id": pid, "title": title, "abstract": "", "authors": ["A"],
                                "source": "manual"}, origin="test", status="reading")[0]


def test_sync_imports_highlights_and_makes_them_searchable(ax):
    add("2501.12948", "DeepSeek-R1")
    res = run_sync()
    assert res == {"annotated_papers": 3, "updated": 2, "removed": 0}
    r1 = annotations.for_paper("2501.12948")
    # reading order: the abstract, then by page; notes without a place last
    assert [(a.kind, a.location) for a in r1] == [("highlight", "abstract"), ("highlight", "p. 4"),
                                                   ("highlight", "p. 12"), ("note", None)]
    assert {a.source for a in r1} == {"alphaxiv"}
    # the missing arXiv paper was added to the library (to_read); the private upload was skipped
    math = papers.get_paper("2402.03300")
    assert math is not None and math["status"] == "to_read"
    assert db.conn().execute("SELECT count(*) FROM papers").fetchone()[0] == 2
    # library search finds a paper by what the user highlighted
    hits = search.search_papers("baseline from group scores", mode="keyword").items
    assert [h.id for h in hits] == ["2402.03300"]
    detail = papers.get_detail("2501.12948")
    assert any(a.comment.startswith("the central claim") for a in detail.annotations)


def test_sync_skips_unchanged_and_removes_stale(ax):
    add("2501.12948", "DeepSeek-R1")
    run_sync()
    ax.note_calls.clear()
    assert run_sync()["updated"] == 0 and ax.note_calls == []          # last-annotated dates unchanged

    # 2402.03300 is no longer annotated; 2501.12948 changed
    ax.listing = LIST_PAGE.replace("last annotated 2026-09-10", "last annotated 2026-09-11").splitlines()
    ax.listing = "\n".join(line for line in ax.listing if "2402.03300" not in line)
    ax.notes["2501.12948"] = NOTES_2501.replace('"We introduce DeepSeek-R1"\n', "")
    res = run_sync()
    assert res["updated"] == 1 and res["removed"] == 1 and ax.note_calls == ["2501.12948"]
    assert annotations.for_paper("2402.03300") == []
    assert len(annotations.for_paper("2501.12948")) == 3
    assert "group scores" not in db.conn().execute(
        "SELECT annotations FROM papers WHERE id = '2402.03300'").fetchone()[0]


def test_sync_keeps_annotations_when_a_fetch_fails(ax):
    add("2501.12948", "DeepSeek-R1")
    run_sync()
    ax.listing = LIST_PAGE.replace("2026-09-10", "2026-09-12")
    ax.notes["2501.12948"] = RuntimeError("alphaXiv timed out")
    job = jobs.get_job(jobs.submit("alphaxiv_notes_sync", trigger="manual"))
    assert job["status"] == "succeeded" and "timed out" in job["log"]
    assert len(annotations.for_paper("2501.12948")) == 4              # kept
    ax.notes["2501.12948"] = NOTES_2501
    ax.note_calls.clear()
    run_sync()
    assert ax.note_calls == ["2501.12948"]                              # retried on the next run


def test_zotero_and_alphaxiv_annotations_coexist(ax):
    pid = add("2501.12948", "DeepSeek-R1")
    with db.transaction() as c:
        annotations.upsert(c, pid, "zotero", "ZANN0001", kind="highlight", text="from zotero", comment="",
                           color=None, location="p. 1", created_at=None, updated_at=None)
    annotations.refresh_paper_text(pid)
    run_sync()
    assert {a.source for a in annotations.for_paper(pid)} == {"zotero", "alphaxiv"}
    text = db.conn().execute("SELECT annotations FROM papers WHERE id = ?", (pid,)).fetchone()[0]
    assert "from zotero" in text and "pure RL without SFT" in text
