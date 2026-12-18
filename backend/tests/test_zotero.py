"""zotero.py: client (headers, retries, Backoff/Retry-After), item mapping, pull sync, outbox push.

All Zotero traffic goes to the stateful fake in test_zotero_support (respx); nothing touches the network.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest
import respx
from test_zotero_support import (
    KEY,
    UID,
    USERNAME,
    FakeZotero,
    add_project_paper,
    make_project,
    mirror,
    outbox,
    project_papers,
    set_connected,
)

from research_assist import (
    annotations,
    arxiv,
    bibtex,
    config,
    db,
    documents,
    jobs,
    papers,
    projects,
    zotero,
)

# Item keys (8 chars, like Zotero's)
DEEPSEEK = "ABCD2345"    # preprint, arXiv via archiveID; BBT key in extra; tags RL + to-read
ATTN = "BCDE3456"        # old arXiv import: journalArticle, arXiv only via extra
DPO = "CDEF4567"         # conferencePaper, arXiv only via url (pdf link), tagged "read"
FOLD = "DEFG5678"        # journalArticle with a DOI (Nature), Zotero BibTeX, native citationKey
SUTTON = "EFGH6789"      # book: no arXiv, no DOI
GRPO = "FGHJ7892"        # preprint with only the arXiv DOI
PDF = "GHJK8923"         # standalone attachment
NOTE = "HJKL9234"        # standalone note
COLL_PHD, COLL_RL, COLL_RG = "QWERTY23", "ASDFGH34", "ZXCVBN45"


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """No chained jobs (enrich would hit arXiv, embed would download a model), no real sleeping."""
    chained: list[str] = []
    monkeypatch.setattr(jobs.JobContext, "chain", lambda self, kind, args=None: chained.append(kind))
    monkeypatch.setattr(arxiv, "fetch_metadata", lambda ids: {})
    monkeypatch.setattr(zotero, "_not_before", 0.0)
    return chained


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    out: list[float] = []
    monkeypatch.setattr(zotero, "_sleep", out.append)
    return out


@pytest.fixture
def zot(sleeps):
    fake = FakeZotero()
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as m:
        m.route(host="api.zotero.org").mock(side_effect=fake)
        yield fake


def build_library(fake: FakeZotero) -> None:
    fake.add_collection(COLL_PHD, "PhD")
    fake.add_collection(COLL_RL, "Reasoning RL", parent=COLL_PHD)
    fake.add_collection(COLL_RG, "Reading group")
    fake.add_item(DEEPSEEK, {
        "itemType": "preprint",
        "title": "DeepSeek-R1: Incentivizing Reasoning Capability in LLMs via Reinforcement Learning",
        "creators": [{"creatorType": "author", "name": "DeepSeek-AI"},
                     {"creatorType": "author", "firstName": "Daya", "lastName": "Guo"}],
        "abstractNote": "We introduce our first-generation reasoning models.",
        "date": "2025-01-22", "url": "http://arxiv.org/abs/2501.12948", "archiveID": "arXiv:2501.12948",
        "repository": "arXiv", "DOI": "10.48550/arXiv.2501.12948",
        "extra": "arXiv:2501.12948 [cs]\nCitation Key: deepseek2025r1",
        "tags": [{"tag": "RL"}, {"tag": "to-read", "type": 1}], "collections": [COLL_RL],
    }, parsed_date="2025-01-22")
    fake.add_item(ATTN, {
        "itemType": "journalArticle", "title": "Attention Is All You Need",
        "creators": [{"creatorType": "author", "firstName": "Ashish", "lastName": "Vaswani"}],
        "publicationTitle": "", "extra": "arXiv: 1706.03762", "date": "2017-06-12",
        "collections": [COLL_RG],
    }, parsed_date="2017-06-12")
    fake.add_item(DPO, {
        "itemType": "conferencePaper",
        "title": "Direct Preference Optimization: Your Language Model is Secretly a Reward Model",
        "creators": [{"creatorType": "author", "firstName": "Rafael", "lastName": "Rafailov"},
                     {"creatorType": "editor", "firstName": "A.", "lastName": "Editor"}],
        "proceedingsTitle": "Advances in Neural Information Processing Systems", "date": "2023",
        "url": "https://arxiv.org/pdf/2305.18290v3", "tags": [{"tag": "Read"}],
    }, parsed_date="2023")
    fake.add_item(FOLD, {
        "itemType": "journalArticle",
        "title": "Highly accurate protein structure prediction with AlphaFold",
        "creators": [{"creatorType": "author", "firstName": "John", "lastName": "Jumper"}],
        "publicationTitle": "Nature", "volume": "596", "pages": "583-589", "date": "August 2021",
        "DOI": "https://doi.org/10.1038/S41586-021-03819-2", "url": "https://www.nature.com/articles/s41586-021-03819-2",
        "citationKey": "jumper2021alphafold", "tags": [{"tag": "biology"}],
    }, parsed_date="2021-08", bibtex=(
        "\n@article{jumper_highly_2021,\n\ttitle = {Highly accurate protein structure prediction with "
        "{AlphaFold}},\n\tvolume = {596},\n\tdoi = {10.1038/s41586-021-03819-2},\n\tjournal = {Nature},"
        "\n\tauthor = {Jumper, John},\n\tyear = {2021},\n\tpages = {583--589},\n}\n"
    ))
    fake.add_item(SUTTON, {
        "itemType": "book", "title": "Reinforcement Learning: An Introduction",
        "creators": [{"creatorType": "author", "firstName": "Richard S.", "lastName": "Sutton"},
                     {"creatorType": "author", "firstName": "Andrew G.", "lastName": "Barto"}],
        "publisher": "MIT Press", "date": "2018", "collections": [COLL_RL],
    }, parsed_date="2018", bibtex=(
        "\n@book{sutton_reinforcement_2018,\n\ttitle = {Reinforcement Learning: An Introduction},"
        "\n\tpublisher = {MIT Press},\n\tauthor = {Sutton, Richard S. and Barto, Andrew G.},\n\tyear = {2018},\n}\n"
    ))
    fake.add_item(GRPO, {
        "itemType": "preprint",
        "title": "DeepSeekMath: Pushing the Limits of Mathematical Reasoning in Open Language Models",
        "creators": [{"creatorType": "author", "firstName": "Zhihong", "lastName": "Shao"}],
        "DOI": "10.48550/arXiv.2402.03300",
    }, parsed_date="2024-02-05")
    fake.add_item(PDF, {"itemType": "attachment", "linkMode": "imported_file", "title": "scan.pdf",
                        "contentType": "application/pdf", "filename": "scan.pdf"})
    fake.add_item(NOTE, {"itemType": "note", "note": "<p>ideas</p>"})


def item_fetches(fake: FakeZotero) -> list[httpx.Request]:
    """The top-level pass's fetches by key (the child pass fetches without BibTeX)."""
    return [r for r in fake.calls("GET", r"/items$") if "bibtex" in r.url.params.get("include", "")]


def run(kind: str) -> dict:
    job = jobs.get_job(jobs.submit(kind, trigger="manual"))
    assert job is not None
    return job


def sync_ok() -> dict:
    job = run("zotero_sync")
    assert job["status"] == "succeeded", (job["error"], job["log"])
    return job


# ================================================================================================
# Item mapping
# ================================================================================================
def _item(data: dict, **meta) -> dict:
    return {"key": "ZZZZ2345", "version": 7, "meta": meta, "data": {"itemType": "journalArticle", **data}}


@pytest.mark.parametrize("data", [
    {"archiveID": "arXiv:2501.12948"},
    {"url": "https://arxiv.org/abs/2501.12948v2"},
    {"url": "http://arxiv.org/pdf/2501.12948v1"},
    {"DOI": "10.48550/arXiv.2501.12948"},
    {"extra": "Some note\narXiv: 2501.12948\nCitation Key: x"},
    {"publicationTitle": "arXiv:2501.12948 [cs]"},
])
def test_arxiv_detected_from_each_signal(data):
    info = zotero.parse_item(_item(data))
    assert info is not None and info.arxiv_id == "2501.12948" and info.doi is None


def test_doi_venue_creators_date_and_keys():
    info = zotero.parse_item(_item({
        "title": "  Highly  accurate\nstructure ", "DOI": "doi:10.1038/S41586-021-03819-2.",
        "publicationTitle": "Nature", "abstractNote": " Abs ",
        "creators": [{"creatorType": "author", "firstName": "John", "lastName": "Jumper"},
                     {"creatorType": "author", "name": "AlphaFold Team"},
                     {"creatorType": "editor", "firstName": "E", "lastName": "D"}],
        "extra": "Citation Key: jumper2021", "tags": [{"tag": " Biology "}, {"tag": "biology"}],
        "collections": ["AAAA2222"],
    }, parsedDate="2021-08"))
    assert info.arxiv_id is None and info.doi == "10.1038/s41586-021-03819-2"
    assert info.title == "Highly accurate structure" and info.abstract == "Abs"
    assert info.authors == ["John Jumper", "AlphaFold Team"]
    assert info.published_date == "2021-08-01" and info.venue == "Nature"
    assert info.cite_key == "jumper2021" and info.tags == ["biology"] and info.collections == ["AAAA2222"]


def test_mapping_edge_cases():
    # DOI in extra (item types without a DOI field); native citationKey wins over extra
    info = zotero.parse_item(_item({"itemType": "bookSection", "extra": "DOI: 10.1007/978-3-030-1\nCitation Key: b",
                                    "citationKey": "a", "bookTitle": "Lecture Notes"}))
    assert info.doi == "10.1007/978-3-030-1" and info.cite_key == "a" and info.venue == "Lecture Notes"
    # editors only → used as authors; arXiv "venue" ignored; unparseable date → None
    info = zotero.parse_item(_item({"creators": [{"creatorType": "editor", "firstName": "E", "lastName": "D"}],
                                    "publicationTitle": "arXiv preprint", "date": "sometime"}))
    assert info.authors == ["E D"] and info.venue is None and info.published_date is None
    assert zotero.parse_item(_item({}, parsedDate="2019")).published_date == "2019-01-01"
    for t in ("attachment", "note", "annotation"):
        assert zotero.parse_item(_item({"itemType": t})) is None
    assert zotero.parse_item({"key": "X", "data": None}) is None


@pytest.mark.parametrize("tags,default,expected", [
    (["to-read"], "done", "to_read"), (["toread"], "done", "to_read"), (["unread"], "done", "to_read"),
    (["read"], "to_read", "done"), (["done", "to-read"], "to_read", "done"), ([], "done", "done"),
    (["ml"], "to_read", "to_read"),
])
def test_initial_status_from_tags(tags, default, expected):
    assert zotero.initial_status(tags, default) == expected


# ================================================================================================
# Client
# ================================================================================================
def test_client_sends_version_and_key_headers(zot):
    with zotero.Client(KEY, UID) as client:
        client.get_json("/collections")
    req = zot.requests[-1]
    assert req.headers["Zotero-API-Version"] == "3" and req.headers["Zotero-API-Key"] == KEY
    assert str(req.url) == f"https://api.zotero.org/users/{UID}/collections"


def test_client_retries_429_with_retry_after(zot, sleeps):
    zot.inject("GET", "/collections", httpx.Response(429, headers={"Retry-After": "7"}, text="Too many"))
    with zotero.Client(KEY, UID) as client:
        data, version = client.get_json("/collections")
    assert data == [] and version == zot.version
    assert sleeps == [7.0] and len(zot.requests) == 2


def test_client_retries_5xx_with_exponential_backoff_then_gives_up(zot, sleeps):
    for _ in range(zotero.MAX_RETRIES + 1):
        zot.inject("GET", "/collections", httpx.Response(503, text="down"))
    with zotero.Client(KEY, UID) as client, pytest.raises(zotero.ZoteroError, match="HTTP 503 .* after 5 attempts"):
        client.get_json("/collections")
    assert sleeps == [2.0, 4.0, 8.0, 16.0]


def test_client_honours_backoff_header_before_next_request(zot, sleeps):
    zot.inject("GET", "/collections", httpx.Response(200, json=[], headers={"Backoff": "30"}))
    with zotero.Client(KEY, UID) as client:
        client.get_json("/collections")   # succeeds; asks us to pause
        assert sleeps == []
        client.get_json("/collections")
    assert len(sleeps) == 1 and 29 <= sleeps[0] <= 30


def test_client_refuses_huge_retry_after(zot, sleeps):
    zot.inject("GET", "/collections", httpx.Response(429, headers={"Retry-After": "3600"}))
    with zotero.Client(KEY, UID) as client, pytest.raises(zotero.ZoteroError, match="rate limiting"):
        client.get_json("/collections")
    assert sleeps == []


def test_client_retries_network_errors(zot, sleeps):
    zot.inject("GET", "/collections", lambda req: (_ for _ in ()).throw(httpx.ConnectTimeout("timed out", request=req)))
    with zotero.Client(KEY, UID) as client:
        assert client.get_json("/collections")[0] == []
    assert sleeps == [2.0]


def test_client_errors_never_contain_the_key(zot):
    zot.keys.clear()
    with zotero.Client(KEY, UID) as client:
        with pytest.raises(zotero.ZoteroAuthError) as e:
            client.key_info()
        assert KEY not in str(e.value)
        with pytest.raises(zotero.ZoteroAuthError) as e:
            client.get_json("/items/top")
        assert "403" in str(e.value) and KEY not in str(e.value)


def test_httpx_request_log_is_redacted(zot, caplog):
    caplog.set_level(logging.INFO, logger="httpx")
    with zotero.Client(KEY, UID) as client:
        client.key_info()
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "api.zotero.org/keys/<redacted>" in text and KEY not in text


# ================================================================================================
# Pull
# ================================================================================================
def test_full_sync_imports_and_merges(zot, hermetic):
    set_connected(default_status="to_read")
    # Already in the library from alphaXiv, with user data that must survive.
    papers.upsert_paper({"arxiv_id": "2501.12948", "title": "DeepSeek-R1", "source": "alphaxiv",
                         "tags": ["llm"], "notes": "my notes", "priority": 2}, origin="alphaxiv_sync", status="reading")
    # A brief suggestion: first Zotero import promotes it.
    papers.upsert_paper({"arxiv_id": "1706.03762", "title": "Attention", "source": "brief"}, origin="brief", status="inbox")
    build_library(zot)

    job = sync_ok()
    res = job["result"]
    assert res["full"] is True and res["items_seen"] == 8 and res["skipped"] == 2
    assert res["papers_created"] == 4 and res["papers_matched"] == 2 and res["errors"] == 0
    assert res["library_version"] == zot.version and db.get_kv("zotero")["library_version"] == zot.version
    assert "items: 8/8 processed" in job["log"] and job["progress"].startswith("done: 8 items")
    assert set(hermetic) == {"enrich", "embed", "fulltext"}

    ds = papers.get_paper("2501.12948")
    assert ds["status"] == "reading" and ds["source"] == "alphaxiv" and ds["notes"] == "my notes"
    assert ds["priority"] == 2 and ds["tags"] == ["llm", "rl", "to-read"]
    assert ds["cite_key"] == "deepseek2025r1" and ds["bibtex"] is None  # arXiv: no Zotero BibTeX

    attn = papers.get_paper("1706.03762")
    assert attn["status"] == "to_read" and attn["source"] == "brief"     # promoted from inbox

    dpo = papers.get_paper("2305.18290")
    assert dpo["status"] == "done" and dpo["source"] == "import"          # tagged "Read"
    assert dpo["venue"] == "Advances in Neural Information Processing Systems"
    assert dpo["authors"] == ["Rafael Rafailov"] and dpo["published_date"] == "2023-01-01"
    assert dpo["url"] == "https://www.alphaxiv.org/abs/2305.18290"

    fold = papers.get_paper("doi:10.1038/s41586-021-03819-2")
    assert fold["doi"] == "10.1038/s41586-021-03819-2" and fold["venue"] == "Nature"
    assert fold["cite_key"] == "jumper2021alphafold" and fold["bibtex_source"] == "zotero"
    assert fold["bibtex"].startswith("@article{jumper2021alphafold,") and fold["published_date"] == "2021-08-01"
    assert fold["url"] == "https://www.nature.com/articles/s41586-021-03819-2" and fold["status"] == "to_read"

    sutton = papers.get_paper(f"zotero:{SUTTON}")
    assert sutton["title"] == "Reinforcement Learning: An Introduction" and sutton["arxiv_id"] is None
    assert sutton["authors"] == ["Richard S. Sutton", "Andrew G. Barto"] and sutton["bibtex_source"] == "zotero"
    assert sutton["bibtex"].startswith("@book{" + sutton["cite_key"] + ",")

    assert papers.get_paper("2402.03300")["title"].startswith("DeepSeekMath")

    assert mirror(DEEPSEEK) == {**mirror(DEEPSEEK), "paper_id": "2501.12948", "item_type": "preprint",
                                "collections": [COLL_RL], "version": zot.items[DEEPSEEK]["version"]}
    assert mirror(PDF) is None and mirror(NOTE) is None
    rows = {r["key"]: dict(r) for r in db.conn().execute("SELECT * FROM zotero_collections")}
    assert rows[COLL_RL]["parent_key"] == COLL_PHD and rows[COLL_RL]["name"] == "Reasoning RL"
    assert rows[COLL_RL]["item_count"] == 2 and rows[COLL_RG]["item_count"] == 1 and rows[COLL_PHD]["item_count"] == 0

    # Zotero's sync recipe: list changed keys and versions, then fetch those items by key.
    listing = zot.calls("GET", r"/items/top$")
    assert len(listing) == 1 and listing[0].url.params["format"] == "versions" and "since" not in listing[0].url.params
    fetches = item_fetches(zot)
    assert len(fetches) == 1
    p = fetches[0].url.params
    assert sorted(p["itemKey"].split(",")) == sorted(zot.items) and p["limit"] == "8"
    assert p["format"] == "json" and p["include"] == "data,bibtex"
    # then the child pass: notes, attachments and annotations anywhere in the library
    (children,) = [r for r in zot.calls("GET", r"/items$") if r.url.params.get("format") == "versions"]
    assert children.url.params["itemType"] == zotero.CHILD_TYPES and "since" not in children.url.params
    assert not zot.calls("GET", r"/deleted$")   # nothing to delete on a first sync
    assert outbox() == []                       # a pull never queues pushes


def test_incremental_sync_versions_and_deletions(zot):
    set_connected()
    build_library(zot)
    sync_ok()
    v1 = db.get_kv("zotero")["library_version"]
    project = make_project("Reading group", COLL_RG)

    zot.update_item(SUTTON, title="RL: An Introduction (2nd ed.)", tags=[{"tag": "textbook"}])
    zot.add_item("JKLM2345", {"itemType": "preprint", "title": "New Paper", "archiveID": "arXiv:2601.00001"})
    zot.delete_item(FOLD)
    zot.trash_item(GRPO)
    zot.delete_collection(COLL_RG)

    zot.requests.clear()
    job = sync_ok()
    res = job["result"]
    listed = zot.calls("GET", r"/(collections|items/top|deleted|items/trash)$")
    # 4 for the top-level pass, /deleted and /items/trash again for the child pass
    assert len(listed) == 6 and all(r.url.params["since"] == str(v1) for r in listed)
    assert res["full"] is False and res["items_seen"] == 2 and res["papers_created"] == 1
    assert res["items_unlinked"] == 2 and res["collections_deleted"] == 1
    sutton = papers.get_paper(f"zotero:{SUTTON}")
    assert sutton["title"] == "Reinforcement Learning: An Introduction"       # user-visible fields not clobbered
    assert sutton["tags"] == ["textbook"]
    assert papers.get_paper("2601.00001") is not None
    assert mirror(FOLD) is None and mirror(GRPO) is None                      # unlinked ...
    assert papers.get_paper("doi:10.1038/s41586-021-03819-2") is not None     # ... papers stay
    assert papers.get_paper("2402.03300") is not None
    assert db.conn().execute("SELECT zotero_collection_key FROM projects WHERE id = ?", (project,)).fetchone()[0] is None
    assert "no longer linked" in job["log"]
    assert db.get_kv("zotero")["library_version"] == zot.version

    again = sync_ok()["result"]
    assert again["items_seen"] == 0 and again["papers_created"] == 0


def test_child_items_become_annotations_notes_and_attachments(zot):
    set_connected()
    build_library(zot)
    zot.add_item("ATTR1234", {"itemType": "attachment", "parentItem": DEEPSEEK, "linkMode": "imported_file",
                              "contentType": "application/pdf", "filename": "r1.pdf", "md5": "abc"})
    zot.add_item("ANNA1234", {"itemType": "annotation", "parentItem": "ATTR1234", "annotationType": "highlight",
                              "annotationText": "pure RL elicits reasoning",
                              "annotationComment": "<p>the <b>key</b> claim</p>",
                              "annotationColor": "#ffd400", "annotationPageLabel": "3"})
    zot.add_item("ANNB1234", {"itemType": "annotation", "parentItem": "ATTR1234", "annotationType": "note",
                              "annotationText": "", "annotationComment": "compare with GRPO"})
    zot.add_item("ANNC1234", {"itemType": "annotation", "parentItem": PDF, "annotationType": "highlight",
                              "annotationText": "on a standalone PDF"})
    zot.add_item("CHNO1234", {"itemType": "note", "parentItem": DEEPSEEK,
                              "note": "<h1>Summary</h1><p>RL works</p><ul><li>no SFT</li></ul>"})
    zot.add_item("AUTO1234", {"itemType": "note", "parentItem": DEEPSEEK,   # Zotero's arXiv translator
                              "note": "<div data-schema-version=\"9\"><p>Comment: 22 pages, ICLR 2025</p></div>"})
    res = sync_ok()["result"]
    assert res["children"] == {**res["children"], "attachments": 2, "notes": 1, "annotations": 2,
                               "standalone_notes": 1, "auto_notes": 1, "unmatched": 1}

    notes = annotations.for_paper("2501.12948")
    assert sorted((a.kind, a.text, a.comment, a.location) for a in notes) == [
        ("highlight", "pure RL elicits reasoning", "the **key** claim", "p. 3"),   # note HTML → markdown
        ("note", "# Summary\n\nRL works\n\n- no SFT", "", None),
        ("note", "compare with GRPO", "", None),
    ]
    assert {a.source for a in notes} == {"zotero"} and notes[0].location == "p. 3" and notes[0].color == "#ffd400"
    row = db.conn().execute("SELECT annotations FROM papers WHERE id = '2501.12948'").fetchone()
    assert "the **key** claim" in row[0] and "compare with GRPO" in row[0]
    att = {r["key"]: dict(r) for r in db.conn().execute("SELECT * FROM zotero_attachments")}
    assert att["ATTR1234"]["parent_key"] == DEEPSEEK and att["ATTR1234"]["content_type"] == "application/pdf"
    assert att[PDF]["parent_key"] is None
    (note,) = documents.list_documents(kind="zotero_note").items
    assert note.title == "ideas" and not note.editable
    assert documents.require(note.id).url == f"https://www.zotero.org/{USERNAME}/items/{NOTE}"

    # incremental: an edited comment, a deleted child note, a trashed standalone note
    zot.update_item("ANNA1234", annotationComment="revised")
    zot.delete_item("CHNO1234")
    zot.trash_item(NOTE)
    zot.requests.clear()
    res = sync_ok()["result"]
    (children,) = [r for r in zot.calls("GET", r"/items$") if r.url.params.get("format") == "versions"]
    assert children.url.params["since"]
    assert res["children"]["annotations"] == 1 and res["children"]["removed"] == 2
    notes = annotations.for_paper("2501.12948")
    assert sorted((a.text, a.comment) for a in notes) == [
        ("compare with GRPO", ""), ("pure RL elicits reasoning", "revised")]
    assert documents.list_documents(kind="zotero_note").items == []
    assert "Summary" not in db.conn().execute("SELECT annotations FROM papers WHERE id = '2501.12948'").fetchone()[0]

    # a newer child format (what _store_child keeps changed) lists every child again, once
    zotero._update_state(children_format=zotero.CHILDREN_FORMAT - 1)
    zot.requests.clear()
    assert sync_ok()["result"]["children"]["annotations"] == 2
    (children,) = [r for r in zot.calls("GET", r"/items$") if r.url.params.get("format") == "versions"]
    assert "since" not in children.url.params
    zot.requests.clear()
    sync_ok()
    (children,) = [r for r in zot.calls("GET", r"/items$") if r.url.params.get("format") == "versions"]
    assert children.url.params["since"]


def test_sync_fetches_large_libraries_in_key_batches(zot, monkeypatch):
    monkeypatch.setattr(zotero, "KEY_BATCH", 2)
    set_connected()
    for i in range(5):
        zot.add_item(f"PAGE{i:04d}", {"itemType": "preprint", "title": f"Paper {i}", "archiveID": f"arXiv:2601.0000{i + 1}"})
    job = sync_ok()
    fetches = item_fetches(zot)
    batches = [r.url.params["itemKey"].split(",") for r in fetches]
    assert [len(b) for b in batches] == [2, 2, 1] and sorted(k for b in batches for k in b) == sorted(zot.items)
    assert [r.url.params["limit"] for r in fetches] == ["2", "2", "1"]
    assert job["result"]["papers_created"] == 5 and "items: 5/5 processed (page 3)" in job["log"]


def test_item_deleted_mid_sync_does_not_hide_other_items(zot, monkeypatch):
    """Items are fetched by key, not by offset: a deletion between two requests cannot shift an item out."""
    monkeypatch.setattr(zotero, "KEY_BATCH", 2)
    set_connected()
    keys = [f"SKIP{i:04d}" for i in range(5)]
    for i, k in enumerate(keys):
        zot.add_item(k, {"itemType": "preprint", "title": f"Paper {i}", "archiveID": f"arXiv:2601.0003{i}"})

    def first_batch_then_delete(request: httpx.Request) -> httpx.Response:
        resp = zot.respond(request)
        zot.delete_item(keys[0])          # the user deletes an item the sync has already fetched
        return resp

    zot.inject("GET", "/items", first_batch_then_delete)
    job = sync_ok()
    assert job["result"]["papers_created"] == 5 and all(mirror(k) for k in keys)
    assert db.get_kv("zotero")["library_version"] < zot.version    # the deletion is still ahead
    again = sync_ok()["result"]
    assert again["items_unlinked"] == 1 and mirror(keys[0]) is None and all(mirror(k) for k in keys[1:])


def test_versions_listing_restarts_when_the_library_changes_between_pages(zot):
    zot.versions_limit = 2                # pretend Zotero pages the versions listing
    set_connected()
    for i in range(5):
        zot.add_item(f"LIST{i:04d}", {"itemType": "preprint", "title": f"Paper {i}", "archiveID": f"arXiv:2601.0004{i}"})

    def first_page_then_add(request: httpx.Request) -> httpx.Response:
        resp = zot.respond(request)
        zot.add_item("LATE0000", {"itemType": "preprint", "title": "Late", "archiveID": "arXiv:2601.00049"})
        return resp

    zot.inject("GET", "/items/top", first_page_then_add)
    job = sync_ok()
    starts = [r.url.params.get("start") for r in zot.calls("GET", r"/items/top$")]
    assert starts == [None, "2", None, "2", "4"]      # changed after the first page: listed again
    assert job["result"]["papers_created"] == 6 and mirror("LATE0000") is not None
    again = sync_ok()["result"]          # from the oldest listing's version: LATE0000 is already mirrored
    assert again["papers_created"] == 0 and again["unchanged"] == again["items_seen"] == 1


def test_sync_keeps_existing_mapping_and_skips_unchanged(zot):
    set_connected()
    zot.add_item("PLAN2345", {"itemType": "document", "title": "Internal memo"})
    sync_ok()
    assert papers.get_paper("zotero:PLAN2345") is not None
    zot.update_item("PLAN2345", DOI="10.5555/memo")       # gains a DOI later: same paper, doi filled in
    sync_ok()
    assert mirror("PLAN2345")["paper_id"] == "zotero:PLAN2345"
    assert papers.get_paper("zotero:PLAN2345")["doi"] == "10.5555/memo" and papers.get_paper("doi:10.5555/memo") is None


def test_sync_merges_by_doi_column_and_bibtex_key(zot):
    set_connected()
    papers.upsert_paper({"arxiv_id": "2305.18290", "title": "Direct Preference Optimization"}, origin="ui")
    db.conn().execute("UPDATE papers SET doi = '10.5555/dpo.neurips' WHERE id = '2305.18290'")
    papers.upsert_paper({"id": "bib:sutton2018", "title": "Reinforcement learning: an introduction",
                         "source": "import"}, origin="import")
    db.conn().execute("UPDATE papers SET cite_key = 'sutton2018' WHERE id = 'bib:sutton2018'")
    zot.add_item("DPOV2345", {"itemType": "conferencePaper", "title": "Direct Preference Optimization",
                              "DOI": "10.5555/DPO.NeurIPS"})
    zot.add_item("SUTT2345", {"itemType": "book", "title": "Reinforcement Learning: An Introduction",
                              "extra": "Citation Key: sutton2018"})
    zot.add_item("OTHR2345", {"itemType": "book", "title": "A different book", "extra": "Citation Key: sutton2018b"})
    res = sync_ok()["result"]
    assert mirror("DPOV2345")["paper_id"] == "2305.18290"
    assert mirror("SUTT2345")["paper_id"] == "bib:sutton2018"
    assert mirror("OTHR2345")["paper_id"] == "zotero:OTHR2345"
    assert res["papers_matched"] == 2 and res["papers_created"] == 1


def test_bbt_key_claims_and_conflicts(zot):
    set_connected()
    papers.upsert_paper({"arxiv_id": "2501.12948", "title": "DeepSeek-R1"}, origin="ui")
    bibtex.set_cite_key("2501.12948", "guo2025deepseek")                        # the user's own key
    papers.upsert_paper({"arxiv_id": "2402.03300", "title": "Other"}, origin="ui")
    bibtex.set_cite_key("2402.03300", "taken2024")
    zot.add_item("KEYA2345", {"itemType": "preprint", "archiveID": "arXiv:2501.12948", "citationKey": "bbt2025r1"})
    zot.add_item("KEYB2345", {"itemType": "preprint", "archiveID": "arXiv:2305.18290", "extra": "Citation Key: TAKEN2024"})
    zot.add_item("KEYC2345", {"itemType": "preprint", "archiveID": "arXiv:2601.00009", "extra": "Citation Key: fresh2026"})
    job = sync_ok()
    assert papers.get_paper("2501.12948")["cite_key"] == "guo2025deepseek"     # set by the user: kept
    assert papers.get_paper("2305.18290")["cite_key"] is None                  # another paper's key (any case)
    assert papers.get_paper("2601.00009")["cite_key"] == "fresh2026"
    assert job["result"]["cite_keys_claimed"] == 1 and job["result"]["cite_key_conflicts"] == 2
    assert "2 Zotero citation keys not applied" in job["log"]


def test_bbt_key_replaces_generated_key_and_follows_changes(zot, monkeypatch):
    """A project built before Zotero was connected gave the paper a generated key; the LaTeX uses BBT's."""
    monkeypatch.setattr(bibtex, "submit_fill", lambda ids=None, **kw: None)
    set_connected()
    papers.upsert_paper({"arxiv_id": "2501.12948", "title": "DeepSeek-R1: Incentivizing Reasoning",
                         "authors": ["Daya Guo"], "published_date": "2025-01-22"}, origin="ui")
    project = make_project("Thesis")
    add_project_paper(project, "2501.12948")
    _, bib = projects.export_bibtex(project)
    assert "{guo2025deepseek," in bib                                          # generated key
    zot.add_item("KEYD2345", {"itemType": "preprint", "archiveID": "arXiv:2501.12948",
                              "citationKey": "guoDeepSeekR1Incentivizing2025"})
    res = sync_ok()["result"]
    assert res["cite_keys_claimed"] == 1 and res["cite_key_conflicts"] == 0
    _, bib = projects.export_bibtex(project)
    assert "{guoDeepSeekR1Incentivizing2025," in bib and "guo2025deepseek," not in bib
    zot.update_item("KEYD2345", citationKey="guo2025deepseekr1")                # changed later in Better BibTeX
    sync_ok()
    assert papers.get_paper("2501.12948")["cite_key"] == "guo2025deepseekr1"
    assert "{guo2025deepseekr1," in projects.export_bibtex(project)[1]


def test_two_items_for_one_paper_keep_the_first_key(zot):
    """Each of two items for one paper has its own Better BibTeX key; edits must not flip the paper's key."""
    set_connected()
    zot.add_item("DUPA2345", {"itemType": "preprint", "archiveID": "arXiv:1706.03762", "title": "Attention",
                              "citationKey": "vaswani2017attention"})
    zot.add_item("DUPB2345", {"itemType": "journalArticle", "title": "Attention (published)",
                              "extra": "arXiv: 1706.03762", "citationKey": "vaswani2017attentiona"})
    sync_ok()
    key = papers.get_paper("1706.03762")["cite_key"]
    first, other = ("DUPA2345", "DUPB2345") if key == "vaswani2017attention" else ("DUPB2345", "DUPA2345")
    for item in (first, other, first):                              # unrelated edits to either copy
        zot.update_item(item, title=f"Attention, edited {item}")
        sync_ok()
        assert papers.get_paper("1706.03762")["cite_key"] == key
    zot.update_item(first, citationKey="vaswani2017attn")          # the key's own item changes it: followed
    sync_ok()
    assert papers.get_paper("1706.03762")["cite_key"] == "vaswani2017attn"
    zot.update_item(other, title="Attention, edited again")
    sync_ok()
    assert papers.get_paper("1706.03762")["cite_key"] == "vaswani2017attn"
    zot.delete_item(first)                                          # once it is gone, the other copy's key wins
    sync_ok()
    zot.update_item(other, title="Attention, edited once more")
    sync_ok()
    assert papers.get_paper("1706.03762")["cite_key"] == zot.items[other]["data"]["citationKey"]


def test_sync_default_status_done(zot):
    db.update_settings({"alphaxiv_two_way_sync": False})  # set_status below must not queue alphaXiv pushes
    set_connected(default_status="done")
    zot.add_item("STAT2345", {"itemType": "preprint", "archiveID": "arXiv:2601.00002"})
    zot.add_item("STAT3456", {"itemType": "preprint", "archiveID": "arXiv:2601.00003", "tags": [{"tag": "unread"}]})
    sync_ok()
    assert papers.get_paper("2601.00002")["status"] == "done"
    assert papers.get_paper("2601.00003")["status"] == "to_read"
    papers.set_status("2601.00002", "reading")
    zot.update_item("STAT2345", tags=[{"tag": "read"}])
    sync_ok()
    assert papers.get_paper("2601.00002")["status"] == "reading"              # never overwritten later
    assert papers.get_paper("2601.00002")["tags"] == ["read"]


def test_linked_collection_drives_project_papers(zot):
    set_connected()
    build_library(zot)
    project = make_project("Reasoning RL", COLL_RL)
    sync_ok()
    assert project_papers(project) == {"2501.12948": "cite", f"zotero:{SUTTON}": "cite"}

    add_project_paper(project, "2305.18290", "related")        # DPO: related locally ...
    add_project_paper(project, f"zotero:{SUTTON}", "related")  # Sutton: user demoted it (push already done)
    add_project_paper(project, "2402.03300", "cite")           # GRPO: cited locally, push still pending
    db.conn().execute(
        "INSERT INTO zotero_outbox(op, project_id, paper_id, args, created_at, updated_at) "
        "VALUES ('add_to_collection', ?, '2402.03300', ?, ?, ?)",
        (project, json.dumps({"collection_key": COLL_RL}), db.now_iso(), db.now_iso()),
    )
    zot.update_item(DPO, collections=[COLL_RL])               # ... added to the collection in Zotero → cite
    zot.update_item(DEEPSEEK, collections=[])                 # removed in Zotero → dropped (was cite)
    zot.update_item(SUTTON, collections=[])                   # removed, but related → kept
    zot.update_item(GRPO, collections=[COLL_RG])              # unrelated change; pending op protects the row
    zot.add_item("ATT22345", {"itemType": "journalArticle", "title": "Attention (dup)",
                              "extra": "arXiv: 1706.03762", "collections": [COLL_RL]})

    res = sync_ok()["result"]
    assert project_papers(project) == {
        "2305.18290": "cite", f"zotero:{SUTTON}": "related", "2402.03300": "cite", "1706.03762": "cite",
    }
    assert res["project_papers_added"] == 2 and res["project_papers_removed"] == 1
    assert [o["status"] for o in outbox()] == ["pending"]     # the pull queued nothing

    # The duplicate item still holds Attention in the collection: removing the other copy keeps the row.
    zot.update_item(ATTN, collections=[COLL_RL])
    sync_ok()
    zot.update_item(ATTN, collections=[])
    sync_ok()
    assert project_papers(project)["1706.03762"] == "cite"


def test_items_deleted_or_trashed_in_zotero_leave_linked_projects(zot, monkeypatch):
    monkeypatch.setattr(bibtex, "submit_fill", lambda ids=None, **kw: None)
    set_connected()
    build_library(zot)
    zot.update_item(GRPO, collections=[COLL_RL])
    zot.update_item(ATTN, collections=[COLL_RL])
    zot.add_item("ATT22345", {"itemType": "journalArticle", "title": "Attention (dup)",
                              "extra": "arXiv: 1706.03762", "collections": [COLL_RL]})
    project = make_project("Reasoning RL", COLL_RL)
    sync_ok()
    assert set(project_papers(project)) == {"2501.12948", f"zotero:{SUTTON}", "2402.03300", "1706.03762"}
    db.conn().execute(   # GRPO: a local change is still waiting to be pushed
        "INSERT INTO zotero_outbox(op, project_id, paper_id, args, created_at, updated_at) "
        "VALUES ('add_to_collection', ?, '2402.03300', ?, ?, ?)",
        (project, json.dumps({"collection_key": COLL_RL}), db.now_iso(), db.now_iso()),
    )

    zot.delete_item(DEEPSEEK)       # deleted → no longer cited
    zot.trash_item(SUTTON)          # in the trash → no longer cited
    zot.delete_item(GRPO)           # pending local op → kept
    zot.delete_item("ATT22345")     # the other copy of Attention is still in the collection → kept
    res = sync_ok()["result"]
    assert project_papers(project) == {"2402.03300": "cite", "1706.03762": "cite"}
    assert res["project_papers_removed"] == 2 and res["items_unlinked"] == 4
    assert mirror(DEEPSEEK) is None and papers.get_paper("2501.12948") is not None   # papers stay
    _, bib = projects.export_bibtex(project)
    assert "deepseek2025r1" not in bib and papers.get_paper(f"zotero:{SUTTON}")["cite_key"] not in bib

    # A full sync (no library version yet) drops mirrored items missing from the listing too.
    db.conn().execute("DELETE FROM zotero_outbox")
    zot.items.pop(ATTN)
    set_connected(library_version=None)
    res = sync_ok()["result"]
    assert res["full"] is True and mirror(ATTN) is None and project_papers(project) == {"2402.03300": "cite"}


def test_sync_revoked_key_marks_disconnected_then_recovers(zot):
    set_connected()
    del zot.keys[KEY]
    job = run("zotero_sync")
    assert job["status"] == "failed" and "no longer accepts the API key" in job["error"]
    status = zotero.get_status()
    assert status.connected is False and "connect Zotero again" in status.last_error
    assert KEY not in job["error"] + job["log"]
    zot.keys[KEY] = __import__("test_zotero_support").key_info(write=False)   # user fixed the key
    sync_ok()
    status = zotero.get_status()
    assert status.connected and status.last_error is None and status.can_write is False


def test_sync_stops_when_disconnected_midway(zot, monkeypatch):
    monkeypatch.setattr(zotero, "KEY_BATCH", 1)
    set_connected()
    for i in range(3):
        zot.add_item(f"STOP{i:04d}", {"itemType": "preprint", "archiveID": f"arXiv:2601.0001{i}"})
    real = zotero._sync_item
    calls = []

    def sync_item(*a, **kw):
        calls.append(1)
        real(*a, **kw)
        config.write_secret(zotero.SECRET_KEY, None)

    monkeypatch.setattr(zotero, "_sync_item", sync_item)
    job = run("zotero_sync")
    assert job["status"] == "failed" and "disconnected during the sync" in job["error"] and len(calls) == 1


def test_sync_not_connected():
    job = run("zotero_sync")
    assert job["status"] == "failed" and "not connected" in job["error"]


def test_bad_item_does_not_stop_sync(zot, monkeypatch):
    set_connected()
    zot.add_item("GOOD2345", {"itemType": "preprint", "archiveID": "arXiv:2601.00020"})
    zot.add_item("BADD2345", {"itemType": "preprint", "archiveID": "arXiv:2601.00021"})
    real = papers.upsert_paper

    def upsert(fields, **kw):
        if fields.get("arxiv_id") == "2601.00021":
            raise ValueError("boom")
        return real(fields, **kw)

    monkeypatch.setattr(papers, "upsert_paper", upsert)
    job = sync_ok()
    assert job["result"]["errors"] == 1 and "item BADD2345: ValueError: boom" in job["log"]
    assert papers.get_paper("2601.00020") is not None


# ================================================================================================
# Push
# ================================================================================================
@pytest.fixture
def linked(zot):
    """Connected (write key), library synced, project 'Reasoning RL' linked to its collection."""
    set_connected()
    build_library(zot)
    project = make_project("Reasoning RL", COLL_RL)
    sync_ok()
    zot.requests.clear()
    return project


def add_paper(arxiv_id: str, **fields) -> str:
    pid, _ = papers.upsert_paper({"arxiv_id": arxiv_id, "title": f"Paper {arxiv_id}", **fields}, origin="ui")
    return pid


def test_hook_enqueues_supersedes_and_never_raises(linked, monkeypatch):
    monkeypatch.setattr(zotero, "submit_push", lambda: None)
    pid = add_paper("2601.00100")
    zotero.on_project_paper_changed(linked, pid, "cite")
    zotero.on_project_paper_changed(linked, pid, "related")
    zotero.on_project_paper_changed(linked, pid, None)
    ops = outbox()
    assert [(o["op"], o["status"]) for o in ops] == [
        ("add_to_collection", "superseded"), ("remove_from_collection", "superseded"),
        ("remove_from_collection", "pending"),
    ]
    assert json.loads(ops[-1]["args"]) == {"collection_key": COLL_RL} and ops[-1]["project_id"] == linked

    other = make_project("Unlinked")
    zotero.on_project_paper_changed(other, pid, "cite")          # not linked → nothing
    zotero.on_project_paper_changed(99999, pid, "cite")          # unknown project → nothing
    assert len(outbox()) == 3

    def boom():
        raise RuntimeError("db gone")

    monkeypatch.setattr(db, "conn", boom)
    zotero.on_project_paper_changed(linked, pid, "cite")         # swallowed


def test_hook_ignored_for_read_only_key(linked):
    db.set_kv("zotero", {**db.get_kv("zotero"), "can_write": False})
    zotero.on_project_paper_changed(linked, add_paper("2601.00101"), "cite")
    assert outbox() == []


def test_push_creates_preprint_item(linked, zot):
    pid = add_paper("2601.00102", title="Scaling Test-Time Compute",
                    authors=["Charlie Snell", "Ludwig van Beethoven", "OpenAI"], abstract="We study.",
                    published_date="2026-01-05")
    add_project_paper(linked, pid, "cite")
    zotero.on_project_paper_changed(linked, pid, "cite")       # INLINE: push runs now

    (post,) = zot.calls("POST", r"/items$")
    assert post.headers["Zotero-Write-Token"] and len(post.headers["Zotero-Write-Token"]) == 32
    (item,) = json.loads(post.content)
    key = bibtex.ensure_cite_key(pid)
    assert item == {
        "itemType": "preprint", "title": "Scaling Test-Time Compute",
        "creators": [
            {"creatorType": "author", "firstName": "Charlie", "lastName": "Snell"},
            {"creatorType": "author", "firstName": "Ludwig", "lastName": "van Beethoven"},
            {"creatorType": "author", "name": "OpenAI"},
        ],
        "abstractNote": "We study.", "date": "2026-01-05", "url": "https://arxiv.org/abs/2601.00102",
        "archiveID": "arXiv:2601.00102", "repository": "arXiv", "DOI": "10.48550/arXiv.2601.00102",
        "extra": f"Citation Key: {key}", "collections": [COLL_RL],
    }
    (op,) = outbox()
    assert op["status"] == "done" and op["attempts"] == 1 and "created preprint NEW00001" in op["last_error"]
    m = mirror("NEW00001")
    assert m["paper_id"] == pid and m["collections"] == [COLL_RL] and m["version"] == zot.items["NEW00001"]["version"]
    # The next pull sees our own item at the version we recorded: nothing changes, no duplicate paper.
    res = sync_ok()["result"]
    assert res["unchanged"] == 1 and res["papers_created"] == 0
    assert zotero.paper_zotero_link(pid) == ("NEW00001", f"https://www.zotero.org/{USERNAME}/items/NEW00001")


def test_item_types_for_venue_and_plain_papers():
    base = {"id": "x", "title": "T", "authors": ["A B"], "abstract": "", "published_date": None, "url": None}
    conf = zotero.item_for_paper({**base, "arxiv_id": "2305.18290", "venue": "NeurIPS 2023",
                                  "bibtex": "@inproceedings{k, title={T}}", "doi": None}, "k", "C1")
    assert conf["itemType"] == "conferencePaper" and conf["proceedingsTitle"] == "NeurIPS 2023"
    assert conf["extra"] == "arXiv: 2305.18290\nCitation Key: k" and conf["url"] == "https://arxiv.org/abs/2305.18290"
    jour = zotero.item_for_paper({**base, "arxiv_id": None, "venue": "Nature", "bibtex": None,
                                  "doi": "10.1038/x", "url": "https://nature.com/x"}, "k2", "C1")
    assert jour["itemType"] == "journalArticle" and jour["publicationTitle"] == "Nature" and jour["DOI"] == "10.1038/x"
    heur = zotero.item_for_paper({**base, "arxiv_id": None, "venue": "Proceedings of ICML", "doi": None}, "k3", "C1")
    assert heur["itemType"] == "conferencePaper"
    plain = zotero.item_for_paper({**base, "arxiv_id": None, "venue": None, "doi": None,
                                   "url": "https://www.alphaxiv.org/abs/ax:1"}, "k4", "C1")
    assert plain["itemType"] == "document" and "url" not in plain and "date" not in plain
    assert zotero.creator_for("Vaswani, Ashish") == {"creatorType": "author", "firstName": "Ashish", "lastName": "Vaswani"}


def test_push_patches_existing_item(linked, zot):
    add_project_paper(linked, "2305.18290", "cite")
    before = zot.items[DPO]["version"]
    zotero.on_project_paper_changed(linked, "2305.18290", "cite")
    assert len(zot.calls("GET", rf"/items/{DPO}$")) == 1
    (patch,) = zot.calls("PATCH", rf"/items/{DPO}$")
    assert patch.headers["If-Unmodified-Since-Version"] == str(before)
    assert json.loads(patch.content) == {"collections": [COLL_RL]}
    assert zot.items[DPO]["data"]["collections"] == [COLL_RL]
    assert mirror(DPO)["collections"] == [COLL_RL] and mirror(DPO)["version"] == zot.items[DPO]["version"]
    assert outbox()[0]["status"] == "done" and not zot.calls("POST")
    # Pull afterwards: no remote change seen, project row intact.
    sync_ok()
    assert project_papers(linked)["2305.18290"] == "cite"


def test_push_412_refetches_and_retries_once(linked, zot):
    add_project_paper(linked, "2305.18290", "cite")

    def concurrent_edit(req):
        zot.update_item(DPO, tags=[{"tag": "edited-elsewhere"}])
        return httpx.Response(412, text="Item has been modified since specified version")

    zot.inject("PATCH", f"/items/{DPO}", concurrent_edit)
    zotero.on_project_paper_changed(linked, "2305.18290", "cite")
    assert len(zot.calls("GET", rf"/items/{DPO}$")) == 2 and len(zot.calls("PATCH", rf"/items/{DPO}$")) == 2
    assert zot.items[DPO]["data"]["collections"] == [COLL_RL]
    assert zot.items[DPO]["data"]["tags"] == [{"tag": "edited-elsewhere"}]   # their edit kept
    assert outbox()[0]["status"] == "done"


def test_push_412_twice_leaves_op_pending(linked, zot):
    add_project_paper(linked, "2305.18290", "cite")
    for _ in range(2):
        zot.inject("PATCH", f"/items/{DPO}", httpx.Response(412, text="modified"))
    zotero.on_project_paper_changed(linked, "2305.18290", "cite")
    (op,) = outbox()
    assert op["status"] == "pending" and op["attempts"] == 1 and "kept changing" in op["last_error"]


def test_push_remove_takes_item_out_never_deletes(linked, zot):
    zotero.on_project_paper_changed(linked, f"zotero:{SUTTON}", None)
    (patch,) = zot.calls("PATCH", rf"/items/{SUTTON}$")
    assert json.loads(patch.content) == {"collections": []}
    assert zot.items[SUTTON]["data"]["collections"] == [] and SUTTON in zot.items
    assert not zot.calls("DELETE")
    assert outbox()[0]["status"] == "done"
    # removing a paper that has no Zotero item is a no-op
    pid = add_paper("2601.00103")
    zotero.on_project_paper_changed(linked, pid, "related")
    assert outbox()[-1]["status"] == "done" and "no Zotero item" in outbox()[-1]["last_error"]


def test_push_recreates_item_deleted_in_zotero(linked, zot):
    add_project_paper(linked, "2305.18290", "cite")
    del zot.items[DPO]                       # gone from Zotero, sync hasn't noticed yet
    zotero.on_project_paper_changed(linked, "2305.18290", "cite")
    assert mirror(DPO) is None and mirror("NEW00001")["paper_id"] == "2305.18290"
    (item,) = json.loads(zot.calls("POST", r"/items$")[0].content)
    assert item["itemType"] == "conferencePaper"            # venue known from the earlier sync


@pytest.mark.parametrize("op", ["add", "remove"])
def test_push_finding_an_item_trashed_drops_it_from_other_linked_projects(zot, op):
    """The push maps the trashed item away, so the next pull cannot drop it: the push must do it."""
    set_connected()
    zot.add_collection("COLLAAAA", "A")
    zot.add_collection("COLLBBBB", "B")
    zot.add_item("ITEMX234", {"itemType": "preprint", "archiveID": "arXiv:1706.03762", "title": "Attention",
                              "collections": ["COLLBBBB"] + (["COLLAAAA"] if op == "remove" else [])})
    pa = make_project("Proj A", "COLLAAAA")
    pb = make_project("Proj B", "COLLBBBB")
    sync_ok()
    assert project_papers(pb) == {"1706.03762": "cite"}
    zot.trash_item("ITEMX234")
    if op == "add":       # before the next pull, the user cites the paper in A
        add_project_paper(pa, "1706.03762", "cite")
        zotero.on_project_paper_changed(pa, "1706.03762", "cite")
    else:                 # ... or stops citing it in A
        db.conn().execute("DELETE FROM project_papers WHERE project_id = ?", (pa,))
        zotero.on_project_paper_changed(pa, "1706.03762", None)
    assert outbox()[-1]["status"] == "done"
    assert mirror("ITEMX234") is None and project_papers(pb) == {}
    assert project_papers(pa) == ({"1706.03762": "cite"} if op == "add" else {})
    sync_ok()
    assert project_papers(pb) == {} and project_papers(pa) == ({"1706.03762": "cite"} if op == "add" else {})
    assert "1706.03762" not in projects.export_bibtex(pb)[1]


def test_push_failures_retry_then_fail_after_five_attempts(linked, zot, monkeypatch):
    monkeypatch.setattr(zotero, "submit_push", lambda: None)
    pid = add_paper("2601.00104")
    add_project_paper(linked, pid, "cite")
    zotero.on_project_paper_changed(linked, pid, "cite")
    for n in range(1, zotero.MAX_ATTEMPTS + 1):
        zot.inject("POST", "/items", httpx.Response(400, text="Invalid property 'archiveID'"))
        job = run("zotero_push")
        assert job["status"] == "succeeded"
        (op,) = outbox()
        assert op["attempts"] == n and "HTTP 400" in op["last_error"]
        assert op["status"] == ("failed" if n == zotero.MAX_ATTEMPTS else "pending")
        assert len(zot.calls("POST", r"/items$")) == n                # one attempt per run
    assert job["result"] == {"done": 0, "failed": 1, "retrying": 0}
    assert zotero.get_status().failed_push == 1


def test_push_skips_stale_ops(linked, zot, monkeypatch):
    monkeypatch.setattr(zotero, "submit_push", lambda: None)
    pid = add_paper("2601.00105")
    zotero.on_project_paper_changed(linked, pid, "cite")     # queued, but the paper isn't cited (row missing)
    job = run("zotero_push")
    assert job["result"]["done"] == 1 and "no longer cited" in outbox()[0]["last_error"]
    assert not zot.calls("POST")


def test_write_token_reuse_is_not_a_duplicate(linked, zot, monkeypatch, hermetic):
    monkeypatch.setattr(zotero, "submit_sync_soon", lambda: hermetic.append("zotero_sync"))
    monkeypatch.setattr(zotero, "submit_push", lambda: None)
    pid = add_paper("2601.00106")
    add_project_paper(linked, pid, "cite")
    zotero.on_project_paper_changed(linked, pid, "cite")
    assert len(outbox()) == 1
    zot.write_tokens.add(zotero._write_token(db.conn().execute("SELECT * FROM zotero_outbox").fetchone()))
    run("zotero_push")
    assert outbox()[0]["status"] == "done" and "earlier attempt" in outbox()[0]["last_error"]
    assert "zotero_sync" in hermetic


def test_create_collection_links_and_pushes_citations(zot):
    set_connected()
    build_library(zot)
    sync_ok()
    project = make_project("Thesis: Chapter 3")
    add_project_paper(project, "2305.18290", "cite")          # has a Zotero item → PATCH
    pid = add_paper("2601.00107")
    add_project_paper(project, pid, "cite")                   # no item → POST
    add_project_paper(project, "2402.03300", "related")       # not pushed
    zot.requests.clear()

    assert zotero.create_project_collection(project) is True
    (post,) = zot.calls("POST", r"/collections$")
    assert json.loads(post.content) == [{"name": "Thesis: Chapter 3", "parentCollection": False}]
    key = db.conn().execute("SELECT zotero_collection_key FROM projects WHERE id = ?", (project,)).fetchone()[0]
    assert key == "NEW00001" and zot.collections[key]["data"]["name"] == "Thesis: Chapter 3"
    assert [c.key for c in zotero.list_collections() if c.project_id == project] == [key]
    assert zot.items[DPO]["data"]["collections"] == [key]
    (new_item,) = json.loads(zot.calls("POST", r"/items$")[0].content)
    assert new_item["collections"] == [key] and new_item["archiveID"] == "arXiv:2601.00107"
    assert [o["status"] for o in outbox()] == ["done", "done", "done"]


def test_create_collection_requires_write_and_reports_failures(zot):
    set_connected(write=False)
    project = make_project("P")
    with pytest.raises(zotero.ZoteroLinkError, match="read-only"):
        zotero.create_project_collection(project)
    set_connected(write=True)
    zot.inject("POST", "/collections", httpx.Response(400, text="Collection name too long"))
    with pytest.raises(zotero.ZoteroError, match="could not create the collection: .*too long"):
        zotero.create_project_collection(project)
    assert [o["status"] for o in outbox()] == ["superseded"]
    with pytest.raises(LookupError):
        zotero.create_project_collection(4242)


def test_read_only_key_fails_pending_ops(linked, zot, monkeypatch):
    monkeypatch.setattr(zotero, "submit_push", lambda: None)
    pid = add_paper("2601.00108")
    add_project_paper(linked, pid, "cite")
    zotero.on_project_paper_changed(linked, pid, "cite")
    db.set_kv("zotero", {**db.get_kv("zotero"), "can_write": False})
    job = run("zotero_push")
    assert job["status"] == "succeeded" and "read-only" in job["progress"]
    assert outbox()[0]["status"] == "failed"


def test_write_403_detects_removed_write_access(linked, zot, monkeypatch):
    monkeypatch.setattr(zotero, "submit_push", lambda: None)
    pid = add_paper("2601.00109")
    add_project_paper(linked, pid, "cite")
    zotero.on_project_paper_changed(linked, pid, "cite")
    zot.keys[KEY] = __import__("test_zotero_support").key_info(write=False)  # write access revoked on zotero.org
    job = run("zotero_push")
    assert job["status"] == "failed" and "read-only now" in job["error"]
    status = zotero.get_status()
    assert status.connected and status.can_write is False and status.failed_push == 1
    assert "read-only" in status.last_error


def test_push_not_connected_is_a_noop():
    job = run("zotero_push")
    assert job["status"] == "succeeded" and job["result"]["skipped"] == "not connected"


def test_trashed_collection_is_treated_as_deleted(zot):
    set_connected()
    zot.add_collection("TRSH2345", "Old project")
    sync_ok()
    project = make_project("Old", "TRSH2345")
    coll = zot.collections["TRSH2345"]
    coll["version"] = coll["data"]["version"] = zot._bump()
    coll["data"]["deleted"] = True
    res = sync_ok()["result"]
    assert res["collections_deleted"] == 1
    assert db.conn().execute("SELECT count(*) FROM zotero_collections").fetchone()[0] == 0
    assert db.conn().execute("SELECT zotero_collection_key FROM projects WHERE id = ?", (project,)).fetchone()[0] is None


def test_push_does_not_hide_remote_edits_from_the_next_pull(linked, zot):
    other = make_project("Reading group", COLL_RG)
    add_project_paper(linked, "2305.18290", "cite")
    # In Zotero, after the last pull: the user tags DPO and files it in the other linked collection ...
    zot.update_item(DPO, tags=[{"tag": "Read"}, {"tag": "favourite"}], collections=[COLL_RG])
    stale = mirror(DPO)["version"]
    # ... then cites it locally: the push adds our collection on top of their change.
    zotero.on_project_paper_changed(linked, "2305.18290", "cite")
    assert zot.items[DPO]["data"]["collections"] == [COLL_RG, COLL_RL]
    assert mirror(DPO)["version"] == stale and mirror(DPO)["collections"] == [COLL_RL]
    res = sync_ok()["result"]
    assert "favourite" in papers.get_paper("2305.18290")["tags"]                 # their edit arrives
    assert project_papers(other) == {"2305.18290": "cite"}                       # their filing arrives
    assert project_papers(linked)["2305.18290"] == "cite" and res["project_papers_removed"] == 0
    assert mirror(DPO)["version"] == zot.items[DPO]["version"]


def test_push_adopts_an_item_added_in_zotero_since_the_last_pull(linked, zot):
    pid = add_paper("2601.00110", title="A Survey of Agentic Reinforcement Learning")
    add_project_paper(linked, pid, "cite")
    zot.add_item("FRSH2345", {"itemType": "preprint", "title": "A survey of agentic reinforcement learning",
                              "archiveID": "arXiv:2601.00110", "tags": [{"tag": "survey"}]})
    zotero.on_project_paper_changed(linked, pid, "cite")
    (search,) = zot.calls("GET", r"/items/top$")
    assert search.url.params["q"] == "A Survey of Agentic Reinforcement Learning"
    assert not zot.calls("POST") and zot.items["FRSH2345"]["data"]["collections"] == [COLL_RL]
    assert "found existing item" in outbox()[0]["last_error"]
    assert mirror("FRSH2345")["version"] == 0 and mirror("FRSH2345")["paper_id"] == pid
    sync_ok()                                                     # the next pull merges the item's fields
    assert papers.get_paper(pid)["tags"] == ["survey"] and project_papers(linked)[pid] == "cite"
    assert mirror("FRSH2345")["version"] == zot.items["FRSH2345"]["version"]


def test_push_does_not_adopt_items_of_other_papers(linked, zot):
    # Same title as an already-mirrored item (DPO), but a different arXiv paper → a new item is created.
    pid = add_paper("2601.00111", title="Direct Preference Optimization: Your Language Model is Secretly a Reward Model")
    add_project_paper(linked, pid, "cite")
    zotero.on_project_paper_changed(linked, pid, "cite")
    assert len(zot.calls("POST", r"/items$")) == 1 and zot.items[DPO]["data"]["collections"] == []
