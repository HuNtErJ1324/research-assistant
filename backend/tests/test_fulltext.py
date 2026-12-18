"""fulltext.py + routes/fulltext.py: PDF sources (arXiv, Zotero), extraction, outcomes, the job, page reads.

No network: every HTTP request goes to respx (an unmocked request fails the test's fetch instead of leaving
the machine). Extraction tests build a tiny real PDF by hand and run the real pdftotext (skipped when it
is not installed); flow tests that don't care about extraction use `fake_extract` instead.
"""

from __future__ import annotations

import shutil
from types import SimpleNamespace

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_zotero_support import KEY, UID, set_connected

from research_assist import arxiv, config, db, fulltext, jobs, papers, passages, zotero
from research_assist.routes import fulltext as r_fulltext
from research_assist.routes import papers as r_papers

needs_pdftotext = pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext not installed")

PAGES = [
    "Attention is all you need. The dominant sequence transduction models are based on recurrent networks.",
    "Second page about transformers: self-attention relates positions of a single sequence.",
    "Third page with results and the conclusion of the paper.",
]
ARXIV_PDF = "https://arxiv.org/pdf/{}"
ZOTERO_FILE = f"https://api.zotero.org/users/{UID}/items/{{}}/file"
STORAGE = "https://zotero-files.example.test/a1b2c3/paper.pdf"


def make_pdf(pages: list[str]) -> bytes:
    """A minimal valid PDF: one Helvetica text page per entry (lines split on newlines)."""
    kids = [4 + 2 * i for i in range(len(pages))]
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(pages)} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, text in enumerate(pages):
        ops = ["BT", "/F1 9 Tf", "12 TL", "40 750 Td"]
        for line in text.split("\n"):
            ops.append("({}) Tj T*".format(line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")))
        stream = "\n".join([*ops, "ET"]).encode()
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
            f"/Contents {kids[i] + 1} 0 R >>".encode()
        )
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for num, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{num} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{off:010d} 00000 n \n".encode() for off in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def fake_pdf(*pages: str) -> bytes:
    """Bytes for `fake_extract`: a PDF magic line, then the pages separated by form feeds."""
    return b"%PDF-fake\n" + "\f".join(pages).encode()


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """No real sleeping, no chained passages_embed (it would load the embedding model), mocked HTTP."""
    sleeps: list[float] = []
    embeds: list[int] = []
    monkeypatch.setattr(arxiv, "_sleep", sleeps.append)
    monkeypatch.setattr(arxiv, "_last_request_at", 0.0)
    monkeypatch.setattr(zotero, "_sleep", lambda s: None)
    monkeypatch.setattr(zotero, "_not_before", 0.0)
    monkeypatch.setattr(passages, "submit_embed", lambda: embeds.append(1))
    with respx.mock(assert_all_called=False) as router:
        yield SimpleNamespace(sleeps=sleeps, embeds=embeds, http=router)


@pytest.fixture
def fake_extract(monkeypatch):
    """extract_pages without pdftotext: `fake_pdf` bytes → their pages (the magic check stays)."""
    def extract(pdf: bytes) -> list[str]:
        if not pdf.startswith(b"%PDF-"):
            raise fulltext.Unavailable("the download is not a PDF")
        return pdf.split(b"\n", 1)[1].decode().split("\f")

    monkeypatch.setattr(fulltext, "extract_pages", extract)
    monkeypatch.setattr(fulltext, "_pdftotext", lambda: "/usr/bin/pdftotext")


def add_arxiv(aid: str, *, status: str = "to_read", added_at: str | None = None) -> str:
    fields = {"arxiv_id": aid, "title": f"Paper {aid}"} | ({"added_at": added_at} if added_at else {})
    pid, _ = papers.upsert_paper(fields, origin="ui", status=status)
    return pid


def add_zotero(item_key: str, attachment: str | None = None, *, link_mode: str = "imported_file",
               content_type: str = "application/pdf", status: str = "to_read") -> str:
    pid, _ = papers.upsert_paper(
        {"id": f"zotero:{item_key}", "title": f"Book chapter {item_key}", "source": "import"}, origin="ui", status=status,
    )
    db.conn().execute(
        "INSERT INTO zotero_items(item_key, paper_id, version, item_type, collections, synced_at) "
        "VALUES (?, ?, 1, 'bookSection', '[]', ?)", (item_key, pid, db.now_iso()),
    )
    if attachment:
        attach(item_key, attachment, link_mode=link_mode, content_type=content_type)
    return pid


def attach(item_key: str, key: str, *, link_mode: str = "imported_file", content_type: str = "application/pdf") -> None:
    db.conn().execute(
        "INSERT INTO zotero_attachments(key, parent_key, content_type, link_mode, filename, version, synced_at) "
        "VALUES (?, ?, ?, ?, 'paper.pdf', 3, ?)", (key, item_key, content_type, link_mode, db.now_iso()),
    )


def run_job(args: dict | None = None) -> dict:
    return jobs.get_job(jobs.submit("fulltext", args or {})) or {}


def row(pid: str) -> dict | None:
    return db.row_dict(db.conn().execute("SELECT * FROM paper_texts WHERE paper_id = ?", (pid,)).fetchone())


def chunk_pages(pid: str) -> list[int]:
    return [r[0] for r in db.conn().execute("SELECT page FROM chunks WHERE paper_id = ? ORDER BY seq", (pid,))]


# ------------------------------------------------------------------------------------------------
# Extraction (real pdftotext)
# ------------------------------------------------------------------------------------------------
@needs_pdftotext
def test_extract_pages_splits_pdf_pages_and_cleans_up():
    pages = fulltext.extract_pages(make_pdf(PAGES))
    assert len(pages) == 3
    assert "Attention is all you need" in pages[0]
    assert "self-attention" in pages[1] and "Attention" not in pages[1]
    assert "conclusion" in pages[2]
    assert list((config.get_config().data_dir / "tmp").iterdir()) == []   # the PDF is not kept


@needs_pdftotext
def test_extract_pages_scanned_and_broken_pdfs():
    with pytest.raises(fulltext.Unavailable, match="scanned"):
        fulltext.extract_pages(make_pdf(["", "", ""]))
    with pytest.raises(fulltext.FetchError, match="pdftotext failed"):
        fulltext.extract_pages(b"%PDF-1.4\nthis is not really a PDF\n")
    assert list((config.get_config().data_dir / "tmp").iterdir()) == []


def test_extract_pages_not_a_pdf_or_no_pdftotext(monkeypatch):
    with pytest.raises(fulltext.Unavailable, match="not a PDF"):
        fulltext.extract_pages(b"<!DOCTYPE html><html>captcha</html>")
    monkeypatch.setattr(fulltext, "_pdftotext", lambda: None)
    with pytest.raises(fulltext.FetchError, match="pdftotext is not installed"):
        fulltext.extract_pages(make_pdf(PAGES))


# ------------------------------------------------------------------------------------------------
# Sources
# ------------------------------------------------------------------------------------------------
@needs_pdftotext
def test_arxiv_papers_indexed_with_page_numbers(hermetic):
    a = add_arxiv("2401.00001", added_at="2026-01-01T00:00:00Z")
    b = add_arxiv("2401.00002", added_at="2026-02-01T00:00:00Z")
    add_arxiv("2401.00003", status="inbox")                     # not in the library: left alone
    route = hermetic.http.get(url__regex=r"https://arxiv\.org/pdf/2401\.0000[12]$").mock(
        return_value=httpx.Response(200, content=make_pdf(PAGES), headers={"Content-Type": "application/pdf"})
    )
    job = run_job()
    assert job["status"] == "succeeded", job
    assert job["result"]["ready"] == 2 and job["result"]["candidates"] == 2
    assert [str(c.request.url) for c in route.calls] == [ARXIV_PDF.format("2401.00001"), ARXIV_PDF.format("2401.00002")]
    assert route.calls[0].request.headers["User-Agent"] == arxiv.USER_AGENT
    assert len(hermetic.sleeps) == 1 and hermetic.sleeps[0] > 2.5      # >= 3 s between arXiv requests
    for pid in (a, b):
        r = row(pid)
        assert r["status"] == "ready" and r["source"] == "arxiv" and r["pages"] == 3 and r["error"] is None
        assert r["attempts"] == 1 and r["chars"] > 100
        assert chunk_pages(pid) == [1, 2, 3]
    assert row("2401.00003") is None
    assert hermetic.embeds == [1]                               # passages_embed chained once
    assert "1/2 2401.00001: 3 pages from arxiv" in job["log"]
    assert "done: 2 indexed" in job["progress"]
    assert run_job()["result"]["candidates"] == 0               # nothing left to do
    assert route.call_count == 2


@needs_pdftotext
def test_zotero_pdf_downloaded_without_leaking_the_key(hermetic):
    set_connected()
    pid = add_zotero("ITEM2345", "ATTA2345")
    add_zotero("ITEM3456", "ATTA3456", link_mode="linked_file")             # not stored in Zotero
    add_zotero("ITEM4567", "ATTA4567", content_type="application/epub+zip")  # not a PDF
    api = hermetic.http.get(ZOTERO_FILE.format("ATTA2345")).mock(
        return_value=httpx.Response(302, headers={"Location": STORAGE})
    )
    storage = hermetic.http.get(STORAGE).mock(return_value=httpx.Response(200, content=make_pdf(PAGES)))
    job = run_job()
    assert job["result"]["candidates"] == 1, job
    r = row(pid)
    assert r["status"] == "ready" and r["source"] == "zotero" and r["pages"] == 3
    assert chunk_pages(pid) == [1, 2, 3]
    assert api.calls[0].request.headers["Zotero-API-Key"] == KEY
    assert "Zotero-API-Key" not in storage.calls[0].request.headers
    assert row("zotero:ITEM3456") is None and row("zotero:ITEM4567") is None


def test_zotero_client_download_file(hermetic):
    hermetic.http.get(ZOTERO_FILE.format("DIRECT01")).mock(return_value=httpx.Response(200, content=b"%PDF-1.4 x"))
    hermetic.http.get(ZOTERO_FILE.format("BIGFILE1")).mock(return_value=httpx.Response(302, headers={"Location": STORAGE}))
    hermetic.http.get(STORAGE).mock(return_value=httpx.Response(200, content=b"x" * 2048))
    hermetic.http.get(ZOTERO_FILE.format("MISSING1")).mock(return_value=httpx.Response(404, text="Not found"))
    with zotero.Client(KEY, UID) as client:
        assert client.download_file("DIRECT01") == b"%PDF-1.4 x"
        assert client.download_file("BIGFILE1") == b"x" * 2048
        with pytest.raises(zotero.ZoteroError, match="larger than"):
            client.download_file("BIGFILE1", max_bytes=1000)
        with pytest.raises(zotero.ZoteroNotFound):
            client.download_file("MISSING1")


def test_zotero_disconnected_defers_in_job_and_fails_fetch_now(hermetic, fake_extract):
    pid = add_zotero("ITEM2345", "ATTA2345")
    job = run_job()
    assert job["result"]["deferred"] == 1 and row(pid) is None          # stays pending for a later run
    assert "skipped for now (the PDF is stored in Zotero, which is not connected)" in job["log"]
    info = fulltext.fetch_one(pid)
    assert info.status == "failed" and "not connected" in (info.error or "")


def test_zotero_without_stored_file_is_unavailable(hermetic, fake_extract):
    set_connected()
    pid = add_zotero("ITEM2345", "ATTA2345")
    hermetic.http.get(ZOTERO_FILE.format("ATTA2345")).mock(return_value=httpx.Response(404, text="Not found"))
    run_job()
    r = row(pid)
    assert r["status"] == "unavailable" and r["source"] == "zotero" and "no stored file" in r["error"]


def test_arxiv_falls_back_to_zotero_pdf(hermetic, fake_extract):
    set_connected()
    pid = add_arxiv("2401.00001")
    db.conn().execute(
        "INSERT INTO zotero_items(item_key, paper_id, version, collections, synced_at) VALUES ('ITEM2345', ?, 1, '[]', ?)",
        (pid, db.now_iso()),
    )
    attach("ITEM2345", "ATTA2345")
    hermetic.http.get(ARXIV_PDF.format("2401.00001")).mock(return_value=httpx.Response(404))
    hermetic.http.get(ZOTERO_FILE.format("ATTA2345")).mock(return_value=httpx.Response(200, content=fake_pdf("one", "two")))
    info = fulltext.fetch_one(pid)
    assert info.status == "ready" and info.source == "zotero" and info.pages == 2


# ------------------------------------------------------------------------------------------------
# Outcomes and retries
# ------------------------------------------------------------------------------------------------
def test_not_a_pdf_and_missing_pdf_are_unavailable_and_not_retried(hermetic, monkeypatch):
    monkeypatch.setattr(fulltext, "_pdftotext", lambda: "/usr/bin/pdftotext")   # never reached
    html = add_arxiv("2401.00001")
    gone = add_arxiv("2401.00002")
    r1 = hermetic.http.get(ARXIV_PDF.format("2401.00001")).mock(
        return_value=httpx.Response(200, html="<html>PDF unavailable</html>")
    )
    r2 = hermetic.http.get(ARXIV_PDF.format("2401.00002")).mock(return_value=httpx.Response(404))
    job = run_job()
    assert job["result"]["unavailable"] == 2
    assert row(html)["status"] == "unavailable" and "not a PDF" in row(html)["error"]
    assert row(gone)["status"] == "unavailable" and "HTTP 404" in row(gone)["error"]
    assert row(gone)["source"] == "arxiv"
    run_job()
    assert r1.call_count == r2.call_count == 1
    assert chunk_pages(html) == []


def test_failures_retried_until_the_cap(hermetic, fake_extract):
    pid = add_arxiv("2401.00001")
    route = hermetic.http.get(ARXIV_PDF.format("2401.00001")).mock(return_value=httpx.Response(503))
    for attempt in range(1, fulltext.MAX_ATTEMPTS + 1):
        job = run_job()
        assert job["result"]["failed"] == 1
        r = row(pid)
        assert r["status"] == "failed" and r["attempts"] == attempt and "HTTP 503" in r["error"]
    assert run_job()["result"]["candidates"] == 0          # capped
    assert route.call_count == fulltext.MAX_ATTEMPTS
    route.mock(return_value=httpx.Response(200, content=fake_pdf("text")))
    info = fulltext.fetch_one(pid)                         # "fetch now" ignores the cap
    assert info.status == "ready" and route.call_count == fulltext.MAX_ATTEMPTS + 1
    assert row(pid)["attempts"] == 1


def test_arxiv_outage_stops_the_run_early(hermetic, fake_extract):
    ids = [add_arxiv(f"2401.0000{i}", added_at=f"2026-01-0{i}T00:00:00Z") for i in range(1, 6)]
    route = hermetic.http.get(url__regex=r"https://arxiv\.org/pdf/.*").mock(side_effect=httpx.ConnectError("down"))
    job = run_job()
    assert route.call_count == fulltext.ARXIV_DOWN_AFTER
    assert job["result"]["failed"] == 3 and job["result"]["deferred"] == 2 and job["result"]["arxiv_stopped"]
    assert [row(i) is not None for i in ids] == [True, True, True, False, False]
    assert "could not reach arXiv" in row(ids[0])["error"]
    assert "arXiv stopped answering" in job["progress"]


def test_one_bad_paper_does_not_stop_the_run(hermetic, fake_extract, monkeypatch):
    bad = add_arxiv("2401.00001", added_at="2026-01-01T00:00:00Z")
    good = add_arxiv("2401.00002", added_at="2026-01-02T00:00:00Z")
    hermetic.http.get(url__regex=r"https://arxiv\.org/pdf/.*").mock(return_value=httpx.Response(200, content=fake_pdf("t")))
    real_store = fulltext._store

    def store(pid, source, pages):
        if pid == bad:
            raise RuntimeError("disk on fire")
        return real_store(pid, source, pages)

    monkeypatch.setattr(fulltext, "_store", store)
    job = run_job()
    assert job["status"] == "succeeded"
    assert job["result"]["failed"] == 1 and job["result"]["ready"] == 1
    assert row(bad)["status"] == "failed" and "RuntimeError: disk on fire" in row(bad)["error"]
    assert row(good)["status"] == "ready"


def test_many_papers_processed_in_slices_oldest_first(hermetic, fake_extract, monkeypatch):
    monkeypatch.setattr(fulltext, "RUN_LIMIT", 4)
    ids = [add_arxiv(f"2402.{i:05d}", added_at=f"2026-01-{i + 1:02d}T00:00:00Z") for i in range(10)]
    route = hermetic.http.get(url__regex=r"https://arxiv\.org/pdf/.*").mock(
        return_value=httpx.Response(200, content=fake_pdf("page one", "page two"))
    )
    first = run_job()
    assert first["result"]["processed"] == 4 and first["result"]["remaining"] == 6
    runs = jobs.list_jobs(kind="fulltext")
    assert [j["result"]["processed"] for j in reversed(runs)] == [4, 4, 2]     # chained follow-ups
    assert all(j["status"] == "succeeded" for j in runs)
    assert [str(c.request.url).rsplit("/", 1)[1] for c in route.calls] == ids
    assert all(row(i)["status"] == "ready" for i in ids)
    assert len(hermetic.embeds) == 3
    assert fulltext.status().pending == 0


def test_requested_ids_first_and_force(hermetic, fake_extract):
    old = add_arxiv("2401.00001", added_at="2026-01-01T00:00:00Z")
    inbox = add_arxiv("2401.00002", status="inbox", added_at="2026-01-02T00:00:00Z")
    route = hermetic.http.get(url__regex=r"https://arxiv\.org/pdf/.*").mock(
        return_value=httpx.Response(200, content=fake_pdf("text"))
    )
    run_job({"paper_ids": [inbox]})                       # requested inbox paper first, then the library
    assert [str(c.request.url).rsplit("/", 1)[1] for c in route.calls] == [inbox, old]
    run_job({"paper_ids": [old]})                         # ready: not refetched without force
    assert route.call_count == 2
    run_job({"paper_ids": [old], "force": True})
    assert route.call_count == 3
    run_job({"force": True})                              # forced sweep: the whole library (not inbox)
    assert route.call_count == 4 and str(route.calls[-1].request.url).endswith(old)


def test_failed_refetch_keeps_the_indexed_text(hermetic, fake_extract):
    pid = add_arxiv("2401.00001")
    fulltext._store(pid, "arxiv", ["first page text", "second page text"])
    hermetic.http.get(ARXIV_PDF.format("2401.00001")).mock(return_value=httpx.Response(503))
    assert fulltext.fetch_one(pid).status == "ready"      # no force: nothing fetched
    info = fulltext.fetch_one(pid, force=True)
    assert info.status == "ready" and info.pages == 2 and info.error.startswith("refetch failed: ")
    assert chunk_pages(pid) == [1, 2]


def test_paper_without_source(hermetic, fake_extract):
    set_connected()
    pid = add_zotero("ITEM2345")                          # a Zotero item without any attachment
    assert run_job()["result"]["candidates"] == 0         # not eligible: the job leaves it alone
    info = fulltext.fetch_one(pid)
    assert info.status == "unavailable" and info.source is None and info.error == fulltext.NO_SOURCE
    assert run_job()["result"]["candidates"] == 0
    attach("ITEM2345", "ATTA2345")                        # a PDF shows up in Zotero: tried again
    hermetic.http.get(ZOTERO_FILE.format("ATTA2345")).mock(return_value=httpx.Response(200, content=fake_pdf("x")))
    run_job()
    assert row(pid)["status"] == "ready" and row(pid)["source"] == "zotero"
    with pytest.raises(LookupError):
        fulltext.fetch_one("no-such-paper")


def test_job_without_pdftotext_fails_clearly(hermetic, monkeypatch):
    monkeypatch.setattr(fulltext, "_pdftotext", lambda: None)
    pid = add_arxiv("2401.00001")
    job = run_job()
    assert job["status"] == "failed" and "pdftotext is not installed" in job["error"]
    assert row(pid) is None                               # still pending once it is installed
    info = fulltext.fetch_one(pid)
    assert info.status == "failed" and "pdftotext is not installed" in info.error


def test_submit_queues_the_job_and_never_raises(hermetic, monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(jobs, "submit", lambda kind, args=None, **kw: seen.append((kind, args, kw)) or 1)
    fulltext.submit()
    fulltext.submit(["b", "a", "b"], force=True)
    assert seen == [("fulltext", {}, {"trigger": "chain"}),
                    ("fulltext", {"paper_ids": ["b", "a"], "force": True}, {"trigger": "chain"})]

    def boom(*a, **kw):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(jobs, "submit", boom)
    fulltext.submit(["x"])                                # logged, not raised


# ------------------------------------------------------------------------------------------------
# Reads
# ------------------------------------------------------------------------------------------------
def test_pages_specs():
    pid = add_arxiv("2401.00001")
    with pytest.raises(LookupError):
        fulltext.pages(pid, None)
    fulltext._store(pid, "arxiv", ["Page one text.", "", "Page three text.", "Page four text."])
    every = fulltext.pages(pid, None)
    assert every.total_pages == 4
    assert [(p.page, p.text) for p in every.pages] == [
        (1, "Page one text."), (2, ""), (3, "Page three text."), (4, "Page four text."),
    ]

    def numbers(spec: str) -> list[int]:
        return [p.page for p in fulltext.pages(pid, spec).pages]

    assert numbers("3") == [3]
    assert numbers(" 2 - 3 ") == [2, 3]
    assert numbers("3-") == [3, 4]
    assert numbers("-2") == [1, 2]
    assert numbers("2-99") == [2, 3, 4]
    assert numbers("all") == [1, 2, 3, 4]
    for bad in ("0", "abc", "4-2", "1,3", "-", "5"):
        with pytest.raises(ValueError):
            fulltext.pages(pid, bad)
    failed = add_arxiv("2401.00002")
    fulltext._upsert(failed, "failed", "arxiv", error="HTTP 503")
    with pytest.raises(LookupError, match="failed: HTTP 503"):
        fulltext.pages(failed, "1")


def test_status_counts():
    ready = add_arxiv("2401.00001")
    failed = add_arxiv("2401.00002")
    add_arxiv("2401.00003")                               # pending
    add_arxiv("2401.00004", status="inbox")               # not eligible
    add_zotero("ITEM2345", "ATTA2345")                    # pending (Zotero PDF)
    add_zotero("ITEM3456")                                # no source: not eligible
    gone = add_zotero("ITEM4567")
    fulltext._store(ready, "arxiv", ["page one " * 50, "page two"])
    fulltext._upsert(failed, "failed", "arxiv", error="HTTP 503")
    fulltext._upsert(gone, "unavailable", None, error=fulltext.NO_SOURCE)
    s = fulltext.status()
    assert (s.eligible, s.ready, s.failed, s.unavailable, s.pending) == (4, 1, 1, 1, 2)
    assert s.chunks == len(chunk_pages(ready)) > 0 and s.embedded == 0
    assert fulltext.text_info(ready).pages == 2 and fulltext.text_info("2401.00003") is None


# ------------------------------------------------------------------------------------------------
# Routes
# ------------------------------------------------------------------------------------------------
@pytest.fixture
def api():
    """The full-text router mounted before the generic papers router, as app.py must do."""
    app = FastAPI()
    app.include_router(r_fulltext.router)
    app.include_router(r_papers.router)
    with TestClient(app) as c:
        yield c


def test_routes(api, hermetic, fake_extract):
    pid = add_arxiv("2401.00001")
    old = add_arxiv("hep-th/9901001")
    assert api.get(f"/api/papers/{pid}/text").status_code == 404
    assert api.get("/api/papers/nope/text").status_code == 404
    assert api.post("/api/papers/nope/text/fetch").status_code == 404
    hermetic.http.get(url__regex=r"https://arxiv\.org/pdf/.*").mock(
        return_value=httpx.Response(200, content=fake_pdf("Alpha page.", "Beta page.", "Gamma page."))
    )
    r = api.post(f"/api/papers/arXiv:{pid}v2/text/fetch")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ready" and r.json()["pages"] == 3 and r.json()["source"] == "arxiv"
    r = api.get(f"/api/papers/{pid}/text", params={"pages": "2-3"})
    assert r.status_code == 200
    assert r.json() == {"paper_id": pid, "total_pages": 3,
                        "pages": [{"page": 2, "text": "Beta page."}, {"page": 3, "text": "Gamma page."}]}
    assert api.get(f"/api/papers/{pid}/text", params={"pages": "x"}).status_code == 422
    assert api.get(f"/api/papers/{pid}/text", params={"pages": "9"}).status_code == 422
    assert api.post(f"/api/papers/{old}/text/fetch").json()["status"] == "ready"   # id with a slash
    assert len(api.get(f"/api/papers/{old}/text").json()["pages"]) == 3
    assert api.post(f"/api/papers/{pid}/text/fetch", params={"force": "true"}).json()["status"] == "ready"
    status = api.get("/api/fulltext").json()
    assert status["eligible"] == 2 and status["ready"] == 2 and status["pending"] == 0 and status["chunks"] == 6
    assert api.get(f"/api/papers/{pid}").json()["id"] == pid                       # papers routes still reachable
