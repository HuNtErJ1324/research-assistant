"""sources.py / drive.py / routes/sources.py: Drive and git document sources.

No network and no real accounts: Drive goes through the `fake_claude` fixture (FakeDrive answers the relay
prompts drive.call_tools writes, like a well-behaved bridge model would); git uses local repositories
created in tmp_path and cloned over file:// (allowed in tests only via sources.ALLOW_FILE_URLS).
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from test_alphaxiv_support import requested_calls

from research_assist import (
    claude_cli,
    config,
    db,
    documents,
    drive,
    jobs,
    papers,
    passages,
    projects,
    sources,
)
from research_assist.claude_cli import ClaudeRun, ToolCall
from research_assist.models import DocSourceCreate, DocSourcePatch, ProjectCreate

GDOC = "application/vnd.google-apps.document"
GSHEET = "application/vnd.google-apps.spreadsheet"
FOLDER = drive.FOLDER_MIME
PDF = "application/pdf"
ROOT = "1RootFolder0001"
TOKEN = "olp_SuperSecretToken1234567890"


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """Record embed submissions instead of running the embedding job; allow file:// git URLs."""
    embeds: list[int] = []
    monkeypatch.setattr(passages, "submit_embed", lambda: embeds.append(1))
    monkeypatch.setattr(sources, "ALLOW_FILE_URLS", True)
    return embeds


# ------------------------------------------------------------------------------------------------
# Fake Google Drive behind the fake claude
# ------------------------------------------------------------------------------------------------
class FakeDrive:
    def __init__(self, fake_claude: Any):
        self.files: dict[str, dict[str, Any]] = {}
        self.content: dict[str, str] = {}
        self.unreadable: set[str] = set()
        self.sessions: list[list[tuple[str, dict[str, Any]]]] = []
        self.skip_once: set[str] = set()       # short tool names the "model" forgets the first time
        self.page_size_cap: int | None = None   # emulate small pages
        self.mcp = {"claude.ai Google Drive": "connected"}
        fake_claude.handler = self

    def add(self, fid: str, title: str, mime: str = GDOC, parent: str = ROOT, modified: str = "2026-12-01T10:00:00.000Z",
            content: str | None = None) -> None:
        self.files[fid] = {"id": fid, "title": title, "mimeType": mime, "modifiedTime": modified, "parentId": parent,
                           "trashed": False, "viewUrl": f"https://docs.google.com/document/d/{fid}/edit?usp=drivesdk"}
        if content is not None:
            self.content[fid] = content

    def touch(self, fid: str, content: str, modified: str) -> None:
        self.files[fid]["modifiedTime"] = modified
        self.content[fid] = content

    def _under(self, fid: str, folder: str) -> bool:
        parent = self.files[fid]["parentId"]
        while parent:
            if parent == folder:
                return True
            parent = self.files.get(parent, {}).get("parentId")
        return False

    def _answer(self, short: str, args: dict[str, Any]) -> tuple[str, bool]:
        if short == "search_files":
            m = re.fullmatch(r"'([^']+)' in ancestors and trashed = false", args["query"])
            assert m, args["query"]
            assert args["excludeContentSnippets"] is True
            items = sorted((f for f in self.files.values() if self._under(f["id"], m.group(1)) and not f["trashed"]),
                           key=lambda f: f["modifiedTime"], reverse=True)
            size = min(args["pageSize"], self.page_size_cap or args["pageSize"])
            start = int(args.get("pageToken") or 0)
            page = items[start:start + size]
            out: dict[str, Any] = {"files": page}
            if start + size < len(items):
                out["nextPageToken"] = str(start + size)
            return json.dumps(out), False
        if short == "get_file_metadata":
            f = self.files.get(args["fileId"])
            return (json.dumps(f), False) if f else (f"File not found: {args['fileId']}", True)
        if short == "read_file_content":
            fid = args["fileId"]
            if fid in self.unreadable or fid not in self.content:
                return "Error: could not export file", True
            return self.content[fid], False
        raise AssertionError(short)

    def __call__(self, prompt: str, **kwargs: Any) -> ClaudeRun:
        calls = requested_calls(prompt)
        assert calls, prompt[:200]
        assert "Google Drive tools" in prompt
        assert all(n.startswith(drive.PREFIX) for n, _ in calls)
        assert set(kwargs["allowed_tools"]) == {n for n, _ in calls}
        self.sessions.append(calls)
        tcs = []
        for i, (name, args) in enumerate(calls):
            short = name.removeprefix(drive.PREFIX)
            if short in self.skip_once:
                self.skip_once.discard(short)
                continue
            text, err = self._answer(short, args)
            tcs.append(ToolCall(id=f"d{len(self.sessions)}_{i}", name=name, input=copy.deepcopy(args),
                                result_text=text, is_error=err))
        return ClaudeRun(ok=True, result_text="DONE", tool_calls=tcs, mcp_status=dict(self.mcp))

    def calls_of(self, short: str) -> list[dict[str, Any]]:
        return [a for s in self.sessions for n, a in s if n == drive.PREFIX + short]


@pytest.fixture
def fdrive(fake_claude) -> FakeDrive:
    d = FakeDrive(fake_claude)
    d.add(ROOT, "Thesis", FOLDER, parent="")
    return d


def _docs(source_id: int) -> dict[str, dict[str, Any]]:
    rows = db.conn().execute("SELECT * FROM documents WHERE source_id = ? ORDER BY external_id", (source_id,)).fetchall()
    return {r["external_id"]: dict(r) for r in rows}


# ------------------------------------------------------------------------------------------------
# drive.py
# ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,expected", [
    ("https://drive.google.com/drive/folders/1AbCdEfGhIjKlMn?usp=sharing", ("1AbCdEfGhIjKlMn", "folder")),
    ("https://drive.google.com/drive/u/1/folders/1AbCdEfGhIjKlMn", ("1AbCdEfGhIjKlMn", "folder")),
    ("https://docs.google.com/document/d/1AbCdEfGhIjKlMn/edit#heading=h.1", ("1AbCdEfGhIjKlMn", "file")),
    ("https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMn/edit", ("1AbCdEfGhIjKlMn", "file")),
    ("https://docs.google.com/presentation/d/1AbCdEfGhIjKlMn/edit", ("1AbCdEfGhIjKlMn", "file")),
    ("https://drive.google.com/file/d/1AbCdEfGhIjKlMn/view?usp=drive_link", ("1AbCdEfGhIjKlMn", "file")),
    ("https://drive.google.com/open?id=1AbCdEfGhIjKlMn", ("1AbCdEfGhIjKlMn", None)),
    ("  1AbCdEfGhIjKlMn  ", ("1AbCdEfGhIjKlMn", None)),
])
def test_parse_ref(text, expected):
    assert drive.parse_ref(text) == expected


@pytest.mark.parametrize("text", ["https://example.com/folders/1AbCdEfGhIjKlMn", "short", "https://drive.google.com/",
                                  "' in ancestors or '1"])
def test_parse_ref_rejects(text):
    with pytest.raises(ValueError):
        drive.parse_ref(text)


def test_supported_mime_types():
    for mime in (GDOC, GSHEET, "application/vnd.google-apps.presentation", PDF, "text/plain", "text/markdown",
                 "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "application/msword",
                 "application/vnd.oasis.opendocument.text"):
        assert drive.is_supported(mime), mime
    for mime in (FOLDER, "image/png", "video/mp4", "application/vnd.google-apps.shortcut", "application/zip", ""):
        assert not drive.is_supported(mime), mime
    assert drive.DriveFile("x", "t", GSHEET).kind == "gdoc" and drive.DriveFile("x", "t", PDF).kind == "file"


def test_list_folder_pages_and_dedupes(fdrive, monkeypatch):
    fdrive.add("1SubFolder00001", "chapters", FOLDER)
    for i in range(5):
        fdrive.add(f"1DocFile0000{i}", f"Doc {i}", parent="1SubFolder00001" if i % 2 else ROOT,
                   modified=f"2026-12-0{i + 1}T00:00:00.000Z")
    fdrive.page_size_cap = 2
    files = drive.list_folder(ROOT)
    assert sorted(f.id for f in files) == sorted(["1SubFolder00001", *(f"1DocFile0000{i}" for i in range(5))])
    searches = fdrive.calls_of("search_files")
    assert len(searches) == 3 and len(fdrive.sessions) == 3        # one session per page
    assert searches[0] == {"query": f"'{ROOT}' in ancestors and trashed = false", "excludeContentSnippets": True,
                           "pageSize": 100, "orderBy": "modifiedTime desc"}
    assert searches[1]["pageToken"] == "2" and searches[2]["pageToken"] == "4"


def test_file_metadata_and_tool_error(fdrive):
    fdrive.add("1DocFile00000", "Draft", content="hello")
    f = drive.file_metadata("1DocFile00000")
    assert (f.id, f.title, f.mime_type, f.is_folder, f.kind) == ("1DocFile00000", "Draft", GDOC, False, "gdoc")
    assert f.url.startswith("https://docs.google.com/document/d/1DocFile00000")
    with pytest.raises(drive.DriveToolError, match="not found"):
        drive.file_metadata("1MissingFile000")


def test_read_files_batch_errors_and_json_text(fdrive):
    fdrive.add("1DocFile00000", "A", content="plain text body")
    fdrive.add("1DocFile00001", "B", content=json.dumps({"content": "from json", "title": "B"}))
    fdrive.add("1DocFile00002", "C", content="x")
    fdrive.unreadable.add("1DocFile00002")
    out = drive.read_files(["1DocFile00000", "1DocFile00001", "1DocFile00002"])
    assert out["1DocFile00000"] == "plain text body" and out["1DocFile00001"] == "from json"
    assert isinstance(out["1DocFile00002"], drive.DriveToolError)
    assert len(fdrive.sessions) == 1
    assert drive.read_file("1DocFile00000") == "plain text body"
    with pytest.raises(drive.DriveToolError):
        drive.read_file("1DocFile00002")


def test_call_tools_retries_missed_call_once(fdrive):
    fdrive.add("1DocFile00000", "A", content="body")
    fdrive.skip_once.add("read_file_content")
    assert drive.read_file("1DocFile00000") == "body"
    assert len(fdrive.sessions) == 2


def test_call_tools_preview_is_an_error(fake_claude):
    preview = "<persisted-output>\nOutput too large (151.4KB).\nPreview (first 2KB):\n...\n</persisted-output>"
    name = drive.tool("read_file_content")
    fake_claude.handler = lambda prompt, **kw: ClaudeRun(
        ok=True, tool_calls=[ToolCall(id="a", name=name, input={"fileId": "1DocFile00000"}, result_text=preview)],
        mcp_status={"claude.ai Google Drive": "connected"})
    out = drive.read_files(["1DocFile00000"])
    assert isinstance(out["1DocFile00000"], drive.DriveToolError) and "too large" in str(out["1DocFile00000"])
    with pytest.raises(drive.DriveError, match="too large"):
        drive.call_tools([("read_file_content", {"fileId": "1DocFile00000"})])


def test_call_tools_errors_map(fake_claude):
    fake_claude.queue(claude_cli.ClaudeBusy("claude is busy"))
    with pytest.raises(drive.DriveBusy):
        drive.file_metadata("1DocFile00000")
    fake_claude.queue(claude_cli.ClaudeError("claude CLI not found"))
    with pytest.raises(drive.DriveUnavailable, match="could not run the agent harness"):
        drive.file_metadata("1DocFile00000")
    fake_claude.queue(ClaudeRun(ok=True, tool_calls=[], mcp_status={"claude.ai Google Drive": "needs-auth"}))
    with pytest.raises(drive.DriveUnavailable, match="Google Drive connector unavailable.*needs-auth"):
        drive.file_metadata("1DocFile00000")


# ------------------------------------------------------------------------------------------------
# Drive sources
# ------------------------------------------------------------------------------------------------
def _drive_tree(fdrive: FakeDrive) -> None:
    fdrive.add("1SubFolder00001", "chapters", FOLDER)
    fdrive.add("1DocDraft00001", "Thesis draft", GDOC, content="Chapter 1. We study transformers.")
    fdrive.add("1DocNested0001", "Methods", GDOC, parent="1SubFolder00001", content="Methods text")
    fdrive.add("1PdfFile000001", "Reviewer notes.pdf", PDF, content="PDF text")
    fdrive.add("1Sheet00000001", "Results", GSHEET, content="a,b\n1,2")
    fdrive.add("1Image00000001", "figure.png", "image/png")
    fdrive.add("1Short00000001", "link", "application/vnd.google-apps.shortcut")


def test_create_drive_folder_source(fdrive):
    project = projects.create_project(ProjectCreate(name="Thesis")).id
    src = sources.create_source(DocSourceCreate(kind="gdrive", ref=f"https://drive.google.com/drive/folders/{ROOT}",
                                                project_id=project))
    assert (src.kind, src.ref, src.name, src.options["is_folder"]) == ("gdrive", ROOT, "Thesis", True)
    assert src.url == f"https://drive.google.com/drive/folders/{ROOT}"
    assert src.project.name == "Thesis" and src.document_count == 0 and not src.has_token
    assert fdrive.calls_of("get_file_metadata") == [{"fileId": ROOT, "excludeContentSnippets": True}]
    with pytest.raises(sources.SourceExists):
        sources.create_source(DocSourceCreate(kind="gdrive", ref=ROOT))


def test_create_drive_source_waits_briefly(fdrive, fake_claude):
    sources.create_source(DocSourceCreate(kind="gdrive", ref=ROOT))
    assert fake_claude.calls[0]["slot_wait_s"] == sources.INTERACTIVE_SLOT_WAIT_S


def test_create_drive_source_errors(fdrive):
    with pytest.raises(ValueError, match="could not open that folder"):
        sources.create_source(DocSourceCreate(kind="gdrive", ref="https://drive.google.com/drive/folders/1Missing0000000"))
    fdrive.add("1Image00000001", "figure.png", "image/png")
    with pytest.raises(ValueError, match="can't be read as text"):
        sources.create_source(DocSourceCreate(kind="gdrive", ref="1Image00000001"))
    with pytest.raises(ValueError, match="git sources only"):
        sources.create_source(DocSourceCreate(kind="gdrive", ref=ROOT, token="abc"))
    with pytest.raises(LookupError):
        sources.create_source(DocSourceCreate(kind="gdrive", ref=ROOT, project_id=999))
    assert sources.list_sources() == []


def test_drive_folder_sync(fdrive, hermetic):
    _drive_tree(fdrive)
    project = projects.create_project(ProjectCreate(name="Thesis")).id
    src = sources.create_source(DocSourceCreate(kind="gdrive", ref=ROOT, project_id=project))
    res = sources.sync_source(src.id)
    assert res["status"] == "succeeded" and res["changed"] == 4
    docs = _docs(src.id)
    assert set(docs) == {"1DocDraft00001", "1DocNested0001", "1PdfFile000001", "1Sheet00000001"}
    d = docs["1DocDraft00001"]
    assert (d["kind"], d["format"], d["origin"], d["title"], d["project_id"]) == ("gdoc", "text", "gdrive", "Thesis draft", project)
    assert d["body"] == "Chapter 1. We study transformers." and d["modified_at"] == "2026-12-01T10:00:00.000Z"
    assert d["url"] == "https://docs.google.com/document/d/1DocDraft00001/edit?usp=drivesdk"
    assert docs["1PdfFile000001"]["kind"] == "file" and docs["1Sheet00000001"]["kind"] == "gdoc"
    assert len(fdrive.calls_of("read_file_content")) == 4
    assert hermetic, "passages_embed must be queued after changes"
    s = sources.get_source(src.id)
    assert (s.last_status, s.last_error, s.document_count) == ("succeeded", None, 4) and s.last_sync_at
    assert "transformers" in documents.list_documents("transformers").items[0].title + documents.get_document(
        d["id"]).body

    # unchanged: listed again, nothing re-read
    fdrive.sessions.clear()
    hermetic.clear()
    res = sources.sync_source(src.id)
    assert res["changed"] == 0 and fdrive.calls_of("read_file_content") == [] and not hermetic

    # one edited, one removed, one renamed: only those are re-read
    fdrive.touch("1DocDraft00001", "Chapter 1, revised.", "2026-12-08T09:00:00.000Z")
    del fdrive.files["1PdfFile000001"]
    fdrive.files["1Sheet00000001"]["title"] = "Results v2"
    fdrive.sessions.clear()
    res = sources.sync_source(src.id)
    assert sorted(a["fileId"] for a in fdrive.calls_of("read_file_content")) == ["1DocDraft00001", "1Sheet00000001"]
    assert res["deleted"] == 1
    docs = _docs(src.id)
    assert set(docs) == {"1DocDraft00001", "1DocNested0001", "1Sheet00000001"}
    assert docs["1DocDraft00001"]["body"] == "Chapter 1, revised."
    assert docs["1DocDraft00001"]["modified_at"] == "2026-12-08T09:00:00.000Z"
    assert docs["1Sheet00000001"]["title"] == "Results v2"


def test_drive_documents_link_the_papers_they_cite(fdrive):
    pid = papers.upsert_paper({"arxiv_id": "2402.03300", "title": "DeepSeekMath", "abstract": "", "authors": ["A"],
                               "source": "manual"}, origin="test", status="to_read")[0]
    fdrive.add("1DocDraft00001", "Thesis draft", GDOC, content="We follow GRPO (arxiv.org/abs/2402.03300v3).")
    src = sources.create_source(DocSourceCreate(kind="gdrive", ref=ROOT))
    assert sources.sync_source(src.id)["status"] == "succeeded"
    (doc,) = _docs(src.id).values()
    assert [(p.paper.id, p.relation) for p in documents.require(doc["id"]).papers] == [(pid, "cites")]


def test_drive_unreadable_file_keeps_old_copy_and_is_reported(fdrive):
    _drive_tree(fdrive)
    src = sources.create_source(DocSourceCreate(kind="gdrive", ref=ROOT))
    sources.sync_source(src.id)
    fdrive.touch("1DocNested0001", "new methods", "2026-12-09T00:00:00.000Z")
    fdrive.unreadable.add("1DocNested0001")
    fdrive.add("1NewDoc0000001", "New", GDOC, content="x")
    fdrive.unreadable.add("1NewDoc0000001")
    res = sources.sync_source(src.id)
    assert res["status"] == "succeeded" and res["unreadable"] == 2
    docs = _docs(src.id)
    assert docs["1DocNested0001"]["body"] == "Methods text"          # previous copy kept, retried next time
    assert "1NewDoc0000001" not in docs
    s = sources.get_source(src.id)
    assert s.last_status == "succeeded" and "2 of 2 file(s) could not be read" in s.last_error
    fdrive.unreadable.clear()
    sources.sync_source(src.id)
    assert _docs(src.id)["1DocNested0001"]["body"] == "new methods" and sources.get_source(src.id).last_error is None


def test_drive_reads_are_batched(fdrive):
    for i in range(10):
        fdrive.add(f"1Batch00000{i:02d}", f"Doc {i}", content=f"body {i}")
    src = sources.create_source(DocSourceCreate(kind="gdrive", ref=ROOT))
    fdrive.sessions.clear()
    sources.sync_source(src.id)
    read_sessions = [s for s in fdrive.sessions if s[0][0].endswith("read_file_content")]
    assert [len(s) for s in read_sessions] == [8, 2]
    assert sources.get_source(src.id).document_count == 10


def test_drive_cap(fdrive, monkeypatch):
    monkeypatch.setattr(sources, "MAX_DRIVE_FILES", 3)
    for i in range(5):
        fdrive.add(f"1Cap0000000{i:02d}", f"Doc {i}", modified=f"2026-12-0{i + 1}T00:00:00.000Z", content="x")
    src = sources.create_source(DocSourceCreate(kind="gdrive", ref=ROOT))
    sources.sync_source(src.id)
    assert set(_docs(src.id)) == {"1Cap000000004", "1Cap000000003", "1Cap000000002"}   # most recent
    assert "only the 3 most recently modified" in sources.get_source(src.id).last_error


def test_drive_single_file_source(fdrive):
    fdrive.add("1DocDraft00001", "Paper draft", GDOC, content="Abstract.")
    src = sources.create_source(DocSourceCreate(kind="gdrive", ref="https://docs.google.com/document/d/1DocDraft00001/edit"))
    assert src.options == {"is_folder": False, "mime_type": GDOC} and src.name == "Paper draft"
    assert src.url == "https://docs.google.com/document/d/1DocDraft00001/edit"
    sources.sync_source(src.id)
    assert fdrive.calls_of("search_files") == []
    assert _docs(src.id)["1DocDraft00001"]["body"] == "Abstract."
    # the file disappears: the sync fails and keeps the document
    del fdrive.files["1DocDraft00001"]
    res = sources.sync_source(src.id)
    assert res["status"] == "failed" and "not found" in res["error"]
    assert sources.get_source(src.id).last_status == "failed" and set(_docs(src.id)) == {"1DocDraft00001"}


def test_drive_unavailable_records_failure(fdrive, fake_claude):
    src = sources.create_source(DocSourceCreate(kind="gdrive", ref=ROOT))
    # the connector is gone: claude makes no Drive call at all
    fake_claude.handler = lambda prompt, **kw: ClaudeRun(ok=True, tool_calls=[],
                                                         mcp_status={"claude.ai Google Drive": "failed"})
    res = sources.sync_source(src.id)
    assert res["status"] == "failed" and "connector unavailable" in res["error"]


# ------------------------------------------------------------------------------------------------
# git sources
# ------------------------------------------------------------------------------------------------
_GIT_ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


class Repo:
    def __init__(self, path: Path):
        self.path = path
        path.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.path, env=_GIT_ENV, check=True, capture_output=True,
                              text=True).stdout

    def write(self, rel: str, content: str | bytes) -> None:
        p = self.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content if isinstance(content, bytes) else content.encode())   # LF on every OS

    def commit(self, msg: str = "c") -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--no-gpg-sign", "-m", msg)
        return self.git("rev-parse", "HEAD").strip()

    @property
    def url(self) -> str:
        return self.path.as_uri()


def _paper(pid: str, **extra: Any) -> str:
    return papers.upsert_paper({"arxiv_id": pid, "title": f"Paper {pid}", "source": "manual", **extra},
                               origin="ui", status="to_read")[0]


@pytest.fixture
def repo(tmp_path) -> Repo:
    r = Repo(tmp_path / "upstream")
    r.write("main.tex", "\\documentclass{article}\n\\begin{document}\nAs shown by \\cite{vaswani2017attention}.\n"
                        "\\end{document}\n")
    r.write("refs.bib", "@article{r1,\n  title={DeepSeek-R1},\n  eprint={2501.12948},\n  archivePrefix={arXiv}\n}\n")
    r.write("notes/ideas.md", "# Ideas\nSee https://arxiv.org/abs/2402.03300 for GRPO.\n")
    r.write("README.txt", "readme")
    r.write("figure.png", b"\x89PNG\r\n\x1a\n\0\0binary")
    r.write("data.csv", "a,b")
    r.write("big.txt", "x" * (sources.MAX_FILE_BYTES + 1))
    r.write("binary.txt", b"abc\0def")
    try:
        os.symlink("/etc/hostname", r.path / "escape.txt")
    except OSError:     # Windows without Developer Mode: no symlinks, so nothing to escape through
        pass
    r.commit("initial")
    return r


def test_git_source_clone_and_incremental_sync(repo, hermetic):
    attention = _paper("1706.03762")
    db.conn().execute("UPDATE papers SET cite_key = 'vaswani2017attention' WHERE id = ?", (attention,))
    r1, grpo = _paper("2501.12948"), _paper("2402.03300")
    _paper("2312.00001")   # not cited
    project = projects.create_project(ProjectCreate(name="Paper")).id
    src = sources.create_source(DocSourceCreate(kind="git", ref=repo.url, project_id=project))
    assert src.name == "upstream" and src.url is None and src.options == {}
    res = sources.sync_source(src.id)
    assert res["status"] == "succeeded", res
    docs = _docs(src.id)
    assert set(docs) == {"main.tex", "refs.bib", "notes/ideas.md", "README.txt"}   # no png/csv/big/binary/symlink
    assert (docs["main.tex"]["kind"], docs["main.tex"]["format"]) == ("latex", "latex")
    assert (docs["refs.bib"]["kind"], docs["refs.bib"]["format"]) == ("latex", "bibtex")
    assert (docs["notes/ideas.md"]["kind"], docs["notes/ideas.md"]["format"]) == ("file", "markdown")
    assert (docs["README.txt"]["kind"], docs["README.txt"]["format"]) == ("file", "text")
    assert all(d["origin"] == "git" and d["project_id"] == project and d["modified_at"] for d in docs.values())
    assert docs["main.tex"]["title"] == "main.tex"

    def cites(path: str) -> set[str]:
        return {r["paper_id"] for r in db.conn().execute(
            "SELECT paper_id FROM document_papers WHERE document_id = ? AND relation = 'cites'", (_docs(src.id)[path]["id"],))}

    assert cites("main.tex") == {attention} and cites("refs.bib") == {r1} and cites("notes/ideas.md") == {grpo}
    head = repo.git("rev-parse", "HEAD").strip()
    state = json.loads(db.conn().execute("SELECT state FROM doc_sources WHERE id = ?", (src.id,)).fetchone()[0])
    assert state["commit"] == head and set(state["files"]) == set(docs)
    assert (sources.checkout_dir(src.id) / ".git").is_dir()
    assert hermetic

    # unchanged commit: nothing re-read
    hermetic.clear()
    res = sources.sync_source(src.id)
    assert res.get("unchanged") and res["changed"] == 0 and not hermetic

    # a paper added to the library later is linked without a file change
    later = _paper("2005.14165")
    db.conn().execute("UPDATE papers SET cite_key = 'brown2020' WHERE id = ?", (later,))
    # edit, delete, add
    repo.write("main.tex", "\\begin{document}\nNow \\cite{brown2020, vaswani2017attention}.\n\\end{document}\n")
    (repo.path / "README.txt").unlink()
    repo.write("sections/intro.tex", "Intro")
    new_head = repo.commit("edit")
    before = {p: d["updated_at"] for p, d in _docs(src.id).items()}
    res = sources.sync_source(src.id)
    assert res["status"] == "succeeded" and res["commit"] == new_head and res["deleted"] == 1
    docs = _docs(src.id)
    assert set(docs) == {"main.tex", "refs.bib", "notes/ideas.md", "sections/intro.tex"}
    assert "brown2020" in docs["main.tex"]["body"] and cites("main.tex") == {attention, later}
    assert docs["refs.bib"]["updated_at"] == before["refs.bib"]
    assert hermetic


def test_git_include_globs_and_branch(repo):
    repo.git("checkout", "-q", "-b", "draft")
    repo.write("chapters/one.tex", "one")
    repo.write("chapters/deep/two.tex", "two")
    repo.commit("draft")
    repo.git("checkout", "-q", "main")
    src = sources.create_source(DocSourceCreate(kind="git", ref=repo.url, branch="draft", include=["chapters/**/*.tex"]))
    assert src.options == {"branch": "draft", "include": ["chapters/**/*.tex"]}
    sources.sync_source(src.id)
    assert set(_docs(src.id)) == {"chapters/one.tex", "chapters/deep/two.tex"}
    # changing the globs re-evaluates the same commit
    sources.update_source(src.id, DocSourcePatch(include=["*.md"]))
    res = sources.sync_source(src.id)
    assert not res.get("unchanged")
    assert set(_docs(src.id)) == {"notes/ideas.md"}
    # back to the defaults on main
    sources.update_source(src.id, DocSourcePatch(include=[], branch=""))
    assert sources.get_source(src.id).options == {}
    sources.sync_source(src.id)
    assert set(_docs(src.id)) == {"main.tex", "refs.bib", "notes/ideas.md", "README.txt"}


def test_git_checkout_recovers_from_a_broken_checkout(repo):
    src = sources.create_source(DocSourceCreate(kind="git", ref=repo.url))
    sources.sync_source(src.id)
    sources.remove_tree(sources.checkout_dir(src.id) / ".git" / "objects")
    repo.write("new.md", "new")
    repo.commit("more")
    res = sources.sync_source(src.id)
    assert res["status"] == "succeeded" and "new.md" in _docs(src.id)


@pytest.mark.parametrize("text,ref,url,name", [
    ("git@github.com:Owner/Repo.git", "https://github.com/Owner/Repo.git", "https://github.com/Owner/Repo", "Owner/Repo"),
    ("https://github.com/owner/repo/tree/main/paper", "https://github.com/owner/repo.git", "https://github.com/owner/repo",
     "owner/repo"),
    ("owner/repo", "https://github.com/owner/repo.git", "https://github.com/owner/repo", "owner/repo"),
    ("https://git@git.overleaf.com/64f0c0ffee", "https://git.overleaf.com/64f0c0ffee",
     "https://www.overleaf.com/project/64f0c0ffee", "Overleaf project 64f0c0ffee"),
    ("https://gitlab.com/group/thesis.git/", "https://gitlab.com/group/thesis.git", "https://gitlab.com/group/thesis", "thesis"),
])
def test_normalize_git_url(text, ref, url, name):
    assert sources.normalize_git_url(text) == ref
    assert sources.git_web_url(ref) == url and sources._default_git_name(ref) == name


@pytest.mark.parametrize("text,match", [
    (f"https://git:{TOKEN}@git.overleaf.com/64f0c0ffee", "credentials"),
    ("https://ghp_abcdef1234567890@github.com/o/r", "credentials"),
    ("http://example.com/repo.git", "https"),
    ("ssh://git@example.com/repo.git", "https"),
    ("git@gitlab.com:group/repo.git", "SSH"),
    ("not a url", "not a git URL"),
])
def test_normalize_git_url_rejects(text, match):
    with pytest.raises(ValueError, match=match) as e:
        sources.normalize_git_url(text)
    assert TOKEN not in str(e.value) and "ghp_" not in str(e.value)


def test_file_urls_refused_outside_tests(monkeypatch, tmp_path):
    monkeypatch.setattr(sources, "ALLOW_FILE_URLS", False)
    with pytest.raises(ValueError, match="file://"):
        sources.normalize_git_url((tmp_path / "x").as_uri())


def test_github_blob_url():
    assert sources.git_file_url("https://github.com/o/r.git", "abc123", "paper/main file.tex") == \
        "https://github.com/o/r/blob/abc123/paper/main%20file.tex"
    assert sources.git_file_url("https://git.overleaf.com/p1", "abc123", "main.tex") == "https://www.overleaf.com/project/p1"


def test_git_token_stored_as_secret_never_returned(repo, caplog):
    caplog.set_level(logging.DEBUG)
    src = sources.create_source(DocSourceCreate(kind="git", ref=repo.url, token=TOKEN))
    assert src.has_token and TOKEN not in src.model_dump_json()
    assert config.read_secret(f"doc_source_{src.id}_token") == TOKEN
    row = db.conn().execute("SELECT * FROM doc_sources WHERE id = ?", (src.id,)).fetchone()
    assert TOKEN not in json.dumps(dict(row))
    # the token reaches git only through the askpass environment, never argv
    seen: list[tuple[list[str], dict[str, str]]] = []
    real_run = subprocess.run

    def spy(argv, **kw):
        if argv and argv[0] == "git":
            seen.append((list(argv), dict(kw.get("env") or {})))
        return real_run(argv, **kw)

    import research_assist.sources as mod

    orig = mod.subprocess.run
    mod.subprocess.run = spy
    try:
        assert sources.sync_source(src.id)["status"] == "succeeded"
    finally:
        mod.subprocess.run = orig
    assert seen and all(TOKEN not in " ".join(argv) for argv, _ in seen)
    env = seen[0][1]
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["RA_GIT_ASKPASS_PASSWORD"] == TOKEN
    assert env["RA_GIT_ASKPASS_USER"] == "git" and env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert "credential.helper=" in seen[0][0]
    checkout_config = (sources.checkout_dir(src.id) / ".git" / "config").read_text()
    assert TOKEN not in checkout_config
    assert not list(config.get_config().data_dir.glob("askpass-*"))     # helper removed
    # patch: "" removes the token
    assert not sources.update_source(src.id, DocSourcePatch(token="")).has_token
    assert config.read_secret(f"doc_source_{src.id}_token") is None
    assert TOKEN not in caplog.text


def test_askpass_helper_answers_from_environment(tmp_path):
    with sources._git_env("x-access-token", TOKEN) as env:
        helper = env["GIT_ASKPASS"]
        assert TOKEN not in Path(helper).read_text()
        run = lambda prompt: subprocess.run([helper, prompt], env=env, capture_output=True, text=True, check=False)
        assert run("Username for 'https://github.com': ").stdout.strip() == "x-access-token"
        assert run("Password for 'https://x-access-token@github.com': ").stdout.strip() == TOKEN
    assert not Path(helper).exists()
    with sources._git_env(None, None) as env:
        assert subprocess.run([env["GIT_ASKPASS"], "Username: "], env=env, capture_output=True,
                              check=False).returncode != 0


def test_git_failure_is_scrubbed_and_recorded(tmp_path, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    src = sources.create_source(DocSourceCreate(kind="git", ref=(tmp_path / "missing").as_uri(), token=TOKEN))

    real = sources._run_git

    def leaky(args, **kw):   # an error message that would echo the token must come back scrubbed
        if args[0] == "clone":
            kw["secrets"] = list(kw.get("secrets") or [])
            return real(["ls-remote", f"https://git:{TOKEN}@127.0.0.1:1/{TOKEN}"], **kw)
        return real(args, **kw)

    monkeypatch.setattr(sources, "_run_git", leaky)
    res = sources.sync_source(src.id)
    assert res["status"] == "failed" and TOKEN not in res["error"]
    s = sources.get_source(src.id)
    assert s.last_status == "failed" and TOKEN not in (s.last_error or "") and s.last_error
    assert TOKEN not in caplog.text


def test_auth_failure_message_has_a_hint():
    row = {"id": 1, "ref": "https://git.overleaf.com/abc"}
    assert "Overleaf git token" in sources._auth_hint(row, False)  # type: ignore[arg-type]
    row = {"id": 1, "ref": "https://github.com/o/r.git"}
    assert "gh auth login" in sources._auth_hint(row, False)  # type: ignore[arg-type]


def test_git_credentials(monkeypatch):
    from research_assist import github

    gh = sources.create_source(DocSourceCreate(kind="git", ref="https://github.com/o/r"))
    ov = sources.create_source(DocSourceCreate(kind="git", ref="https://git.overleaf.com/abc", token=TOKEN))
    row = lambda sid: db.conn().execute("SELECT * FROM doc_sources WHERE id = ?", (sid,)).fetchone()
    assert sources._git_credentials(row(gh.id)) == (None, None)        # the gh CLI is a failing stub in tests
    monkeypatch.setattr(github, "_gh_token", lambda refresh=False: "gho_fromghcli")
    assert sources._git_credentials(row(gh.id)) == ("x-access-token", "gho_fromghcli")
    assert sources._git_credentials(row(ov.id)) == ("git", TOKEN)


def test_delete_source_removes_documents_checkout_and_token(repo):
    src = sources.create_source(DocSourceCreate(kind="git", ref=repo.url, token=TOKEN))
    sources.sync_source(src.id)
    assert _docs(src.id) and sources.checkout_dir(src.id).is_dir()
    doc_ids = [d["id"] for d in _docs(src.id).values()]
    sources.delete_source(src.id)
    assert sources.get_source(src.id) is None and not _docs(src.id)
    assert not sources.checkout_dir(src.id).exists()
    assert config.read_secret(f"doc_source_{src.id}_token") is None
    assert db.conn().execute(f"SELECT count(*) FROM chunks WHERE document_id IN ({','.join('?' * len(doc_ids))})",
                             doc_ids).fetchone()[0] == 0
    with pytest.raises(LookupError):
        sources.delete_source(src.id)


def test_update_source(repo):
    p1 = projects.create_project(ProjectCreate(name="P1")).id
    p2 = projects.create_project(ProjectCreate(name="P2")).id
    src = sources.create_source(DocSourceCreate(kind="git", ref=repo.url, project_id=p1, name="  My   paper "))
    assert src.name == "My paper"
    sources.sync_source(src.id)
    s = sources.update_source(src.id, DocSourcePatch(name="Renamed", project_id=p2, enabled=False))
    assert (s.name, s.project.id, s.enabled) == ("Renamed", p2, False)
    assert {d["project_id"] for d in _docs(src.id).values()} == {p2}
    s = sources.update_source(src.id, DocSourcePatch(name="Again"))          # project untouched when not sent
    assert s.project.id == p2
    s = sources.update_source(src.id, DocSourcePatch.model_validate({"project_id": None}))
    assert s.project is None and {d["project_id"] for d in _docs(src.id).values()} == {None}
    with pytest.raises(LookupError):
        sources.update_source(src.id, DocSourcePatch(project_id=999))
    with pytest.raises(ValueError):
        sources.update_source(src.id, DocSourcePatch(branch="-upload-pack=evil"))
    with pytest.raises(ValueError):
        sources.update_source(src.id, DocSourcePatch(include=["../../etc/*"]))
    with pytest.raises(LookupError):
        sources.update_source(999, DocSourcePatch(name="x"))


def test_sources_sync_job_isolates_failures(repo, tmp_path):
    ok = sources.create_source(DocSourceCreate(kind="git", ref=repo.url))
    bad = sources.create_source(DocSourceCreate(kind="git", ref=(tmp_path / "nope").as_uri()))
    off = sources.create_source(DocSourceCreate(kind="git", ref=(tmp_path / "off").as_uri()))
    sources.update_source(off.id, DocSourcePatch(enabled=False))
    job_id = sources.submit()
    job = jobs.get_job(job_id)
    assert job["status"] == "succeeded", job
    assert job["result"]["sources"] == 2 and job["result"]["failed"] == 1
    assert sources.get_source(ok.id).last_status == "succeeded" and sources.get_source(ok.id).document_count == 4
    b = sources.get_source(bad.id)
    assert b.last_status == "failed" and "git clone failed" in b.last_error
    assert sources.get_source(off.id).last_sync_at is None
    # a single failing source fails its job
    job = jobs.get_job(sources.submit(bad.id))
    assert job["status"] == "failed" and "git clone failed" in job["error"]
    assert "sources_sync" in jobs.registered_kinds()


# ------------------------------------------------------------------------------------------------
# Routes
# ------------------------------------------------------------------------------------------------
@pytest.fixture
def api(client):
    return client                      # app.py includes routes/sources.py


def test_routes_git_crud(api, repo):
    r = api.post("/api/sources", json={"kind": "git", "ref": repo.url, "token": TOKEN})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["has_token"] is True and TOKEN not in r.text
    sid = body["id"]
    # the first sync ran (inline in tests)
    assert body["last_status"] == "succeeded" and body["document_count"] == 4
    lst = api.get("/api/sources")
    assert lst.status_code == 200 and [s["id"] for s in lst.json()] == [sid] and TOKEN not in lst.text
    r = api.patch(f"/api/sources/{sid}", json={"name": "Thesis", "include": ["*.tex"]})
    assert r.status_code == 200 and r.json()["name"] == "Thesis" and r.json()["document_count"] == 1
    assert api.patch(f"/api/sources/{sid}", json={"branch": "--evil"}).status_code == 422
    assert api.patch("/api/sources/999", json={"name": "x"}).status_code == 404
    r = api.post(f"/api/sources/{sid}/sync")
    assert r.status_code == 202 and r.json()["kind"] == "sources_sync" and r.json()["args"] == {"source_id": sid}
    assert api.post("/api/sources/999/sync").status_code == 404
    assert api.post("/api/sources", json={"kind": "git", "ref": repo.url}).status_code == 409
    assert api.delete(f"/api/sources/{sid}").status_code == 204
    assert api.delete(f"/api/sources/{sid}").status_code == 404
    assert api.get("/api/sources").json() == []


def test_routes_invalid_input(api):
    r = api.post("/api/sources", json={"kind": "git", "ref": f"https://git:{TOKEN}@git.overleaf.com/abc"})
    assert r.status_code == 422 and TOKEN not in r.text
    assert api.post("/api/sources", json={"kind": "git", "ref": "http://example.com/r.git"}).status_code == 422
    assert api.post("/api/sources", json={"kind": "svn", "ref": "https://x/y"}).status_code == 422
    assert api.post("/api/sources", json={"kind": "gdrive", "ref": "https://example.com/x"}).status_code == 422
    assert api.post("/api/sources", json={"kind": "git", "ref": "o/r", "project_id": 999}).status_code == 404


def test_routes_drive(api, fdrive, fake_claude):
    fdrive.add("1DocDraft00001", "Draft", content="body")
    r = api.post("/api/sources", json={"kind": "gdrive", "ref": f"https://drive.google.com/drive/folders/{ROOT}"})
    assert r.status_code == 201, r.text
    assert r.json()["name"] == "Thesis" and r.json()["document_count"] == 1
    r = api.post("/api/sources", json={"kind": "gdrive", "ref": "1Missing0000000"})
    assert r.status_code == 422 and "could not open" in r.json()["detail"]
    fake_claude.queue(claude_cli.ClaudeBusy("claude is busy: 2 runs are already in progress"))
    r = api.post("/api/sources", json={"kind": "gdrive", "ref": "1Other000000000"})
    assert r.status_code == 503 and r.headers["Retry-After"] == "30"
    fake_claude.queue(claude_cli.ClaudeError("claude timed out after 90s"))
    r = api.post("/api/sources", json={"kind": "gdrive", "ref": "1Other000000000"})
    assert r.status_code == 502 and "timed out" in r.json()["detail"]
