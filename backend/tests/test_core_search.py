"""search.py + embeddings.py: FTS sanitising, snippets, weights, filters, sorts, hybrid/semantic, profiles."""

from __future__ import annotations

import numpy as np
import pytest

from research_assist import db, embeddings, papers, search


@pytest.fixture(autouse=True)
def guard(monkeypatch, fake_claude):
    monkeypatch.setattr(papers, "submit_outbox", lambda: None)
    yield
    embeddings.reset_backend()


@pytest.fixture
def fake_embedder():
    embeddings.set_backend(embeddings.hashed_bow_embed, embeddings.hashed_bow_embed)
    return embeddings


def add(pid, title, abstract="", status="to_read", **extra):
    papers.upsert_paper({"arxiv_id": pid, "title": title, "abstract": abstract, "source": "manual", **extra},
                        origin="ui", status=status)
    return pid


@pytest.fixture
def library():
    add("2501.00001", "Group relative policy optimization for reasoning", "We study GRPO for math reasoning.",
        tags=["rl"], priority=2, published_date="2025-01-05")
    add("2501.00002", "Scaling laws for data mixtures", "Reinforcement signals are absent here; pretraining only.",
        published_date="2025-02-01")
    add("2501.00003", "On-policy distillation of language models", "Student samples, teacher scores (reasoning).",
        status="reading", tags=["distill", "rl"], published_date="2024-12-01")
    add("2501.00004", "Long context architectures", "State space models & <b>attention</b> hybrids.", status="inbox")
    add("2501.00005", "Archived reasoning paper", "Old reasoning work.", status="archived")
    return ["2501.00001", "2501.00002", "2501.00003", "2501.00004", "2501.00005"]


# ------------------------------------------------------------------------------------------------
# Query sanitising and snippets
# ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("q", "expected"),
    [
        ("reasoning", '"reasoning"*'),
        ("GRPO reasoning", '"GRPO"* "reasoning"*'),
        ("on-policy", '"on policy"*'),
        ('"policy optimization" rl', '"policy optimization" "rl"'),
        ("a AND b OR NOT c NEAR", '"a" "b" "c"'),
        ('reason* (x OR y) ^col: "unbalanced', '"reason"* "x" "y" "col"* "unbalanced"*'),
        ("", None),
        ("*** () :: --", None),
        ('""', None),
    ],
)
def test_fts_query(q, expected):
    assert search.fts_query(q) == expected


@pytest.mark.parametrize("q", ['"', "'", "AND", "NEAR(", "col:x", "a\"b\"c", "-x", "x*y", "\\", "🙂 emoji", "NOT"])
def test_weird_queries_never_raise(library, q):
    for mode in ("keyword", "hybrid", "semantic"):
        res = search.search_papers(q, mode=mode)
        assert res.total >= 0


def test_snippet_is_escaped_with_marks(library):
    res = search.search_papers("attention", status=["all"], mode="keyword")
    assert res.total == 1
    snip = res.items[0].snippet
    assert "<mark>attention</mark>" in snip
    assert "&lt;b&gt;" in snip and "&amp;" in snip and "<b>" not in snip
    assert search.render_snippet(None) is None


# ------------------------------------------------------------------------------------------------
# Keyword search, filters, sorting
# ------------------------------------------------------------------------------------------------
def test_default_status_filter_and_all(library):
    assert search.search_papers(None).total == 3
    assert search.search_papers(None, status=["all"]).total == 5
    assert {h.id for h in search.search_papers(None, status=["inbox", "archived"]).items} == {"2501.00004", "2501.00005"}
    assert search.search_papers("reasoning", mode="keyword").total == 2           # archived excluded
    assert search.search_papers("reasoning", status=["all"], mode="keyword").total == 3


def test_title_matches_outrank_abstract_matches(library):
    add("2501.00006", "Reinforcement learning from human feedback", "")
    res = search.search_papers("reinforcement", mode="keyword")
    assert [h.id for h in res.items] == ["2501.00006", "2501.00002"]
    assert res.items[0].score > res.items[1].score


def test_filters_tag_folder_source(library):
    assert {h.id for h in search.search_papers(None, tag="RL").items} == {"2501.00001", "2501.00003"}
    now = db.now_iso()
    db.conn().execute("INSERT INTO folders(folder_id, name, type, synced_at) VALUES ('f1','F','custom',?)", (now,))
    db.conn().execute("INSERT INTO paper_folders VALUES ('2501.00002','f1')")
    assert [h.id for h in search.search_papers(None, folder="f1").items] == ["2501.00002"]
    assert search.search_papers(None, source="alphaxiv").total == 0
    assert search.search_papers("reasoning", tag="distill", mode="keyword").total == 1


def test_sorts_order_and_pagination(library):
    pub = [h.id for h in search.search_papers(None, sort="published").items]
    assert pub == ["2501.00002", "2501.00001", "2501.00003"]
    assert [h.id for h in search.search_papers(None, sort="published", order="asc").items] == pub[::-1]
    titles = [h.title for h in search.search_papers(None, sort="title").items]
    assert titles == sorted(titles, key=str.lower)
    assert search.search_papers(None, sort="priority").items[0].id == "2501.00001"
    page = search.search_papers(None, sort="added", limit=2, offset=2)
    assert page.total == 3 and len(page.items) == 1
    assert search.search_papers("reasoning", mode="keyword", sort="title").items[0].id == "2501.00001"
    empty = search.search_papers("zzzzunknown", mode="keyword")
    assert empty.items == [] and empty.total == 0


def test_listing_has_no_score_or_snippet(library):
    item = search.search_papers(None).items[0]
    assert item.score is None and item.snippet is None


# ------------------------------------------------------------------------------------------------
# Embeddings + semantic / hybrid
# ------------------------------------------------------------------------------------------------
def test_real_model_never_loads_under_pytest():
    assert embeddings.available() is False
    assert embeddings.available(allow_download=True) is False
    assert embeddings.ensure_paper_embeddings() == 0


def test_embeddings_store_and_staleness(library, fake_embedder):
    assert embeddings.available()
    assert embeddings.ensure_paper_embeddings() == 5
    assert embeddings.ensure_paper_embeddings() == 0
    ids, m = embeddings.vectors()
    assert len(ids) == 5 and m.dtype == np.float32
    assert np.allclose(np.linalg.norm(m, axis=1), 1.0, atol=1e-5)
    row = db.conn().execute("SELECT * FROM embeddings WHERE paper_id = '2501.00001'").fetchone()
    assert row["text_hash"] == embeddings.text_hash(embeddings.paper_text(papers.get_paper("2501.00001")))
    assert row["dim"] == 256 and len(row["vector"]) == 256 * 4
    # text change → re-embedded; cache refreshes
    db.conn().execute("UPDATE papers SET abstract = 'new text' WHERE id = '2501.00001'")
    assert embeddings.ensure_paper_embeddings() == 1
    sub_ids, sub = embeddings.vectors(["2501.00003", "missing", "2501.00001"])
    assert sub_ids == ["2501.00003", "2501.00001"] and sub.shape == (2, 256)
    papers.delete_paper("2501.00002")
    assert "2501.00002" not in embeddings.vectors()[0]


def test_semantic_search_disabled_setting(library, fake_embedder):
    db.update_settings({"semantic_search": False})
    assert not embeddings.available()
    res = search.search_papers("policy optimization", mode="semantic")   # falls back to keyword
    assert [h.id for h in res.items] == ["2501.00001"] and res.items[0].snippet is not None


def test_hybrid_fuses_keyword_and_semantic(library, fake_embedder):
    embeddings.ensure_paper_embeddings()
    # FTS ANDs the words, so only 00003 has both; 00001 is about reasoning too (a semantic match);
    # 00002 shares no word with the query, so it is no match at all.
    kw = search.search_papers("reasoning distillation", mode="keyword")
    hy = search.search_papers("reasoning distillation", mode="hybrid")
    assert [h.id for h in kw.items] == ["2501.00003"]
    assert {h.id for h in hy.items} == {"2501.00003", "2501.00001"}
    assert hy.total == len(hy.items) == 2
    assert hy.items[0].id == "2501.00003" and hy.items[0].score > hy.items[-1].score
    assert all(h.score is not None for h in hy.items)
    sem = search.search_papers("policy optimization reasoning", mode="semantic")
    assert sem.items[0].id == "2501.00001" and sem.items[0].snippet is None
    assert "2501.00002" not in {h.id for h in sem.items} and sem.total == len(sem.items)
    paged = search.search_papers("reasoning distillation", mode="hybrid", limit=1, offset=1)
    assert paged.total == 2 and paged.items[0].id == hy.items[1].id
    by_title = search.search_papers("reasoning distillation", mode="hybrid", sort="title")
    assert [h.title for h in by_title.items] == sorted((h.title for h in by_title.items), key=str.lower)
    assert by_title.total == 2


def _zebra_library() -> None:
    add("2501.99999", "Zebra finch song learning", "Birdsong in juvenile finches.")
    for i in range(30):
        add(f"2601.{i:05d}", f"Image segmentation study {i}", "Convolutional priors for medical images.")
    db.conn().execute("UPDATE papers SET added_at = '2025-01-01T00:00:00Z' WHERE id = '2501.99999'")  # oldest
    embeddings.ensure_paper_embeddings()


def test_unrelated_papers_are_not_semantic_matches(fake_embedder):
    _zebra_library()
    assert search.search_papers("zebra", mode="keyword").total == 1
    for mode in ("hybrid", "semantic"):
        res = search.search_papers("zebra", mode=mode)
        assert [h.id for h in res.items] == ["2501.99999"] and res.total == 1, mode
        # a date sort reorders the matches; it never lets the rest of the library in
        added = search.search_papers("zebra", mode=mode, sort="added")
        assert [h.id for h in added.items] == ["2501.99999"] and added.total == 1, mode
    assert search.search_papers("quantum chromodynamics", mode="semantic").total == 0
    seg = search.search_papers("segmentation", mode="hybrid", sort="title")
    assert seg.total == 30 and "2501.99999" not in {h.id for h in seg.items}


def test_keyword_matches_survive_a_strict_cutoff(library):
    """Hybrid keeps every FTS match even when no paper clears the semantic cutoff."""
    strict = embeddings.MatchCutoff(floor=0.999)
    embeddings.set_backend(embeddings.hashed_bow_embed, embeddings.hashed_bow_embed, cutoff=strict)
    embeddings.ensure_paper_embeddings()
    kw = search.search_papers("reasoning", mode="keyword")
    hy = search.search_papers("reasoning", mode="hybrid", sort="added")
    assert {h.id for h in hy.items} == {h.id for h in kw.items} == {"2501.00001", "2501.00003"}
    assert hy.total == kw.total == 2
    assert search.search_papers("reasoning", mode="semantic").total == 0


def test_match_cutoff_rules():
    cut = embeddings.MatchCutoff(floor=0.6, margin=0.12, above_median=0.08, min_reference=5)
    embeddings.set_backend(embeddings.hashed_bow_embed, embeddings.hashed_bow_embed, cutoff=cut)
    assert embeddings.match_cutoff() is cut
    sims = np.array([0.5] * 10 + [0.9])
    assert search.match_cutoff(sims, 0.9) == pytest.approx(0.78)          # within the margin of the best
    assert search.match_cutoff(np.array([0.3] * 10), 0.55) == pytest.approx(0.6)   # the floor
    typical = np.array([0.66] * 10 + [0.75])
    assert search.match_cutoff(typical, 0.75) == pytest.approx(0.74)      # must stand out from the library
    assert search.match_cutoff(typical[:4], 0.75) == pytest.approx(0.63)  # too few papers for a median
    capped = embeddings.MatchCutoff(floor=0.6, margin=0.12, above_median=0.08, median_cap=0.7, min_reference=5)
    embeddings.set_backend(embeddings.hashed_bow_embed, embeddings.hashed_bow_embed, cutoff=capped)
    assert search.match_cutoff(typical, 0.75) == pytest.approx(0.70)      # strong similarity is enough
    on_topic = np.array([0.8] * 10 + [0.85])                              # most of the library is about it
    assert search.match_cutoff(on_topic, 0.85) == pytest.approx(0.73)
    embeddings.set_backend(embeddings.hashed_bow_embed, embeddings.hashed_bow_embed,
                           cutoff=embeddings.MatchCutoff(floor=0.2))
    assert search.match_cutoff(typical, 0.75) == pytest.approx(0.2)       # disabled tests are skipped
    embeddings.reset_backend()
    assert embeddings.match_cutoff() is embeddings.BGE_SMALL_CUTOFF


def _baseline_embed(texts: list[str]) -> np.ndarray:
    """Bag of words plus a constant shared component: unrelated texts score 0.5, like a real model's
    high baseline (bge-small puts unrelated papers at 0.45-0.65)."""
    bow = embeddings.hashed_bow_embed(texts)
    norms = np.linalg.norm(bow, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return np.hstack([np.ones((len(texts), 1), dtype=np.float32), bow / norms])


def test_bge_calibration_drops_a_high_baseline(fake_embedder):
    embeddings.set_backend(_baseline_embed, _baseline_embed, cutoff=embeddings.BGE_SMALL_CUTOFF)
    _zebra_library()
    _, matrix = embeddings.vectors()
    qv = embeddings.embed_query("zebra")
    assert float(np.min(matrix @ qv)) == pytest.approx(0.5, abs=1e-5)    # every paper looks half-related
    hy = search.search_papers("zebra", mode="hybrid", sort="added")
    assert [h.id for h in hy.items] == ["2501.99999"] and hy.total == 1
    sem = search.search_papers("image segmentation", mode="semantic", sort="added")
    assert sem.total == 30 and "2501.99999" not in {h.id for h in sem.items}


def test_hybrid_without_vectors_still_returns_keyword_hits(library, fake_embedder):
    res = search.search_papers("reasoning", mode="hybrid")      # nothing embedded yet
    assert {h.id for h in res.items} == {"2501.00001", "2501.00003"}


def test_rank_by_profile_semantic(library, fake_embedder):
    ranked = search.rank_by_profile([("policy optimization reasoning GRPO", 1.0), ("scaling data", 0.2)],
                                    statuses=("to_read", "reading"))
    assert ranked[0][0] == "2501.00001"
    assert {pid for pid, _ in ranked} == {"2501.00001", "2501.00002", "2501.00003"}
    assert embeddings.indexed_count() >= 3          # embedded on demand
    ex = search.rank_by_profile([("reasoning", 1.0)], statuses=("to_read", "reading"), exclude={"2501.00001"}, limit=1)
    assert len(ex) == 1 and ex[0][0] != "2501.00001"
    assert search.rank_by_profile([("x", 1.0)], statuses=()) == []


def test_rank_by_profile_keyword_fallback_and_bonuses(library):
    ranked = search.rank_by_profile([("data mixtures scaling", 1.0)], statuses=("to_read", "reading"))
    assert ranked[0][0] == "2501.00002"
    # with no profile, priority and recency bonuses order the backlog
    ranked = search.rank_by_profile([], statuses=("to_read",))
    assert ranked[0][0] == "2501.00001" and ranked[0][1] > ranked[1][1]


def test_malformed_tags_json_does_not_break_listing(library):
    db.conn().execute("UPDATE papers SET tags = 'not json' WHERE id = '2501.00002'")
    assert search.search_papers(None, tag="rl").total == 2
    assert [t.tag for t in papers.list_tags()] == ["rl", "distill"]
    assert papers.get_paper("2501.00002")["tags"] == []


@pytest.mark.live
def test_live_real_model(monkeypatch, library):
    """Downloads bge-small (~65 MB) into the test's temp data dir and runs a semantic search."""
    monkeypatch.setenv("RA_ALLOW_MODEL_IN_TESTS", "1")
    monkeypatch.setattr(embeddings, "_model", None)      # restored afterwards: later tests stay model-free
    assert embeddings.available(allow_download=True)
    assert embeddings.ensure_paper_embeddings() == 5
    res = search.search_papers("reinforcement learning for math problem solving", mode="semantic", status=["all"])
    assert res.items[0].id in {"2501.00001", "2501.00005"}
    # bge-small scores unrelated text around 0.5; the calibrated cutoff keeps it out
    assert embeddings.match_cutoff() is embeddings.BGE_SMALL_CUTOFF
    assert search.search_papers("zebra finch song learning", mode="semantic", status=["all"]).total == 0
    assert search.search_papers("Geoffrey Hinton", mode="hybrid", status=["all"]).total == 0
