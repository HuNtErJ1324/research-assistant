"""bibtex.py: cite keys, parsing, generation, DBLP/arXiv resolution (respx), export, job 'bibtex_fill', routes."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest
import respx

from research_assist import arxiv, bibtex, db, jobs, papers

SEARCH = bibtex.DBLP_SEARCH_URL
SPARQL = bibtex.DBLP_SPARQL_URL


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    """No real waiting, fresh caches / DBLP cooldown; record bibtex_fill submissions instead of running them."""
    waits: dict[str, list[float]] = {"dblp": [], "arxiv": []}
    monkeypatch.setattr(bibtex, "_sleep", lambda s: waits["dblp"].append(s))
    monkeypatch.setattr(arxiv, "_sleep", lambda s: waits["arxiv"].append(s))
    monkeypatch.setattr(arxiv, "_last_request_at", 0.0)
    bibtex.reset_state()
    yield waits
    bibtex.reset_state()


@pytest.fixture
def fills(monkeypatch) -> list[list[str] | None]:
    calls: list[list[str] | None] = []
    monkeypatch.setattr(bibtex, "submit_fill", lambda ids=None, **kw: calls.append(ids) or 1)
    return calls


def paper(aid: str | None = "1706.03762", title: str = "Attention Is All You Need",
          authors: tuple[str, ...] = ("Ashish Vaswani", "Noam Shazeer"), date: str | None = "2017-06-12", **kw: Any) -> str:
    fields: dict[str, Any] = {"title": title, "authors": list(authors), "published_date": date,
                              "categories": ["cs.CL", "cs.LG"], "source": "manual", **kw}
    if aid:
        fields["arxiv_id"] = aid
    pid, _ = papers.upsert_paper(fields, origin="test")
    return pid


# ------------------------------------------------------------------------------------------------
# Cite keys
# ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name,last", [
    ("Ashish Vaswani", "vaswani"),
    ("Jürgen Schmidhuber", "schmidhuber"),
    ("Łukasz Kaiser", "kaiser"),
    ("Bjørn Ødegård", "odegard"),
    ("Martin Luther King Jr.", "king"),
    ("van der Maaten, Laurens", "vandermaaten"),
    (r"{\"U}nal, Ali", "unal"),
    (r"Andr\'{e} Martins", "martins"),
    ("{Google DeepMind}", "googledeepmind"),
    ("Zhang Wei 张伟", "wei"),
    ("", ""),
])
def test_author_last_name(name, last):
    assert bibtex.author_last_name(name) == last


def test_base_key_scheme():
    assert bibtex.base_cite_key(["Daya Guo"], "2025-01-22", "DeepSeek-R1: Incentivizing Reasoning") == "guo2025deepseek"
    assert bibtex.base_cite_key(["Alexey Dosovitskiy"], "2020", "An Image is Worth 16x16 Words") == "dosovitskiy2020image"
    assert bibtex.base_cite_key(["Éva Tardos"], None, "On the Ünïcode Title") == "tardosunicode"
    assert bibtex.base_cite_key([], "2019", "The 2019 report") == "anon2019report"


def test_ensure_key_collisions_and_stability():
    a = paper("1706.03762")
    b = paper("1706.99991", title="Attention is all you need, again", authors=("Áshish Vaswáni",))
    c = paper("1706.99992", title="Attention: a survey", authors=("A. Vaswani",))
    assert [bibtex.ensure_cite_key(p) for p in (a, b, c)] == ["vaswani2017attention", "vaswani2017attentionb",
                                                                 "vaswani2017attentionc"]
    # Stable: later metadata changes never change an assigned key.
    db.conn().execute("UPDATE papers SET title = 'Completely different', published_date = '2030-01-01' WHERE id = ?", (a,))
    assert bibtex.ensure_cite_key(a) == "vaswani2017attention"
    with pytest.raises(LookupError):
        bibtex.ensure_cite_key("nope")


def test_claim_and_set_cite_key():
    a, b = paper("1706.03762"), paper("2501.12948", title="DeepSeek-R1", authors=("Daya Guo",), date="2025-01-22")
    assert bibtex.claim_cite_key(a, "Vaswani2017Attention-BBT")
    assert bibtex.claim_cite_key(a, "Vaswani2017Attention-BBT")          # idempotent
    assert not bibtex.claim_cite_key(a, "other")                         # already keyed
    assert not bibtex.claim_cite_key(b, "vaswani2017attention-bbt")      # taken (case-insensitive)
    assert not bibtex.claim_cite_key(b, "has space") and not bibtex.claim_cite_key("missing", "k")
    assert bibtex.ensure_cite_key(b) == "guo2025deepseek"
    bibtex.store_entry(b, "@misc{x, title={DeepSeek-R1}}", "arxiv")
    assert bibtex.set_cite_key(b, "r1") == "r1"
    assert papers.get_paper(b)["bibtex"].startswith("@misc{r1,")         # entry key follows the cite key
    with pytest.raises(bibtex.CiteKeyConflict):
        bibtex.set_cite_key(b, "VASWANI2017ATTENTION-BBT")
    with pytest.raises(ValueError):
        bibtex.set_cite_key(b, "bad{key}")


def _key_source(pid: str) -> str | None:
    return db.conn().execute("SELECT cite_key_source FROM papers WHERE id = ?", (pid,)).fetchone()[0]


def test_zotero_key_replaces_only_generated_and_zotero_keys():
    a = paper("2501.12948", title="DeepSeek-R1: Incentivizing Reasoning", authors=("Daya Guo",), date="2025-01-22")
    assert bibtex.ensure_cite_key(a) == "guo2025deepseek" and _key_source(a) == "auto"
    bibtex.store_entry(a, "@misc{x, title={DeepSeek-R1}}", "arxiv")
    assert not bibtex.claim_cite_key(a, "guoDeepSeekR1Incentivizing2025")                # an import never replaces one
    assert bibtex.claim_cite_key(a, "guoDeepSeekR1Incentivizing2025", source="zotero")   # Better BibTeX does
    got = papers.get_paper(a)
    assert got["cite_key"] == "guoDeepSeekR1Incentivizing2025" and _key_source(a) == "zotero"
    assert got["bibtex"].startswith("@misc{guoDeepSeekR1Incentivizing2025,")             # stored entry follows
    assert bibtex.claim_cite_key(a, "guo2025deepseekr1", source="zotero")               # changed later in BBT
    b = paper("1706.03762")
    assert bibtex.ensure_cite_key(b) == "vaswani2017attention"
    assert not bibtex.claim_cite_key(a, "VASWANI2017ATTENTION", source="zotero")         # another paper's key
    assert papers.get_paper(a)["cite_key"] == "guo2025deepseekr1"
    # keys the user set or imported stay
    bibtex.set_cite_key(b, "mine")
    assert _key_source(b) == "user" and not bibtex.claim_cite_key(b, "vaswaniAttention2017", source="zotero")
    c = paper("2402.03300", title="DeepSeekMath", authors=("Zhihong Shao",), date="2024-02-05")
    assert bibtex.claim_cite_key(c, "shao:2024") and _key_source(c) == "imported"
    assert not bibtex.claim_cite_key(c, "shaoDeepSeekMath2024", source="zotero")
    assert [papers.get_paper(p)["cite_key"] for p in (b, c)] == ["mine", "shao:2024"]
    # keys from before cite_key_source existed: the generated form counts as generated, any other as the user's
    d = paper("2305.18290", title="Direct Preference Optimization", authors=("Rafael Rafailov",), date="2023-05-29")
    e = paper("2305.99999", title="Direct Preference Optimization, again", authors=("Rafael Rafailov",), date="2023")
    db.conn().execute("UPDATE papers SET cite_key = 'rafailov2023directb', cite_key_source = NULL WHERE id = ?", (d,))
    db.conn().execute("UPDATE papers SET cite_key = 'dpo', cite_key_source = NULL WHERE id = ?", (e,))
    assert bibtex.claim_cite_key(d, "rafailovDirectPreference2023", source="zotero")
    assert not bibtex.claim_cite_key(e, "rafailovDPO2023", source="zotero")
    assert papers.get_paper(e)["cite_key"] == "dpo"


def test_store_entry_rewrites_key_and_respects_user():
    pid = paper("1706.03762")
    bibtex.store_entry(pid, "  @InProceedings{ whatever ,\n title={T}, doi={https://doi.org/10.5555/ABC.1},"
                            " booktitle={NeurIPS}}", "imported")
    row = papers.get_paper(pid)
    assert row["cite_key"] == "vaswani2017attention" and row["bibtex_source"] == "imported"
    assert row["bibtex"].startswith("@InProceedings{vaswani2017attention,")
    assert row["doi"] == "10.5555/abc.1" and row["venue"] == "NeurIPS"
    bibtex.store_entry(pid, "@misc{u, title={Mine}}", "user")
    bibtex.store_entry(pid, "@misc{d, title={DBLP}}", "dblp")                # never overwrites 'user'
    assert papers.get_paper(pid)["bibtex"] == "@misc{vaswani2017attention, title={Mine}}"
    with pytest.raises(ValueError):
        bibtex.store_entry(pid, "not bibtex", "user")
    with pytest.raises(ValueError):
        bibtex.store_entry(pid, "@misc{a, title={A}} @misc{b, title={B}}", "user")
    with pytest.raises(LookupError):
        bibtex.store_entry("missing", "@misc{a, title={A}}", "arxiv")


# ------------------------------------------------------------------------------------------------
# Parsing
# ------------------------------------------------------------------------------------------------
BIB = r"""
% My thesis bibliography -- exported by JabRef
@string{jmlr = "Journal of Machine Learning Research"}
@String(neurips = {Advances in Neural Information Processing Systems})
@preamble{"\newcommand{\noopsort}[1]{}"}
@comment{jabref-meta: databaseType:bibtex; @article{not_an_entry, title={inside a comment}}}

@article{kingma2014adam,
  title={Adam: A Method for Stochastic Optimization},
  author={Kingma, Diederik P. and Ba, Jimmy},
  journal={arXiv preprint arXiv:1412.6980},
  year={2014}
}

@inproceedings{vaswani2017attention,
  title     = {Attention Is All You Need},
  author    = {Vaswani, Ashish and Shazeer, Noam and Parmar, Niki},
  booktitle = neurips # " 30",
  pages     = {5998--6008},
  year      = 2017,
  month     = dec,
}

@article{srivastava2014dropout,
  author = {Nitish Srivastava and Geoffrey Hinton and Alex Krizhevsky},
  title = {Dropout: A Simple Way to Prevent Neural Networks from Overfitting},
  journal = jmlr, volume = {15}, number = {56}, pages = {1929--1958}, year = {2014},
}

@book{goodfellow2016deep,
  title={Deep {L}earning},
  author={Goodfellow, Ian and Bengio, Yoshua and Courville, Aaron},
  publisher={MIT Press},
  year={2016}
}

@article{lecun2015deep,
  title={Deep learning},
  author={LeCun, Yann and Bengio, Yoshua and Hinton, Geoffrey},
  journal={Nature}, volume={521}, number={7553}, pages={436--444},
  year={2015}, doi={10.1038/nature14539},
  abstract={Deep learning lets {computational {models}} \"{u}ber {nested {braces}}.}
}

@misc(guo2025deepseek,
  title = "DeepSeek-R1: Incentivizing Reasoning Capability in {LLMs} (v2)",
  author = "{DeepSeek-AI} and Daya Guo",
  eprint = {2501.12948v2}, archivePrefix = {arXiv}, primaryClass = {cs.CL}, year = {2025})

@misc{rao2020doi, title={Some arXiv paper}, doi={10.48550/arXiv.2012.00001}}

@inproceedings{broken,
  title = {Missing brace,
  year = 2020
}
"""


def test_parse_realistic_bib():
    entries = bibtex.parse_bibtex(BIB)
    ids = [e["ID"] for e in entries]
    assert ids == ["kingma2014adam", "vaswani2017attention", "srivastava2014dropout", "goodfellow2016deep",
                   "lecun2015deep", "guo2025deepseek", "rao2020doi", "broken"]
    by = {e["ID"]: e for e in entries}
    assert "_error" in by["broken"] and "never closed" in by["broken"]["_error"]
    assert by["vaswani2017attention"]["booktitle"] == "Advances in Neural Information Processing Systems 30"
    assert by["vaswani2017attention"]["month"] == "December"            # common strings
    assert by["srivastava2014dropout"]["journal"] == "Journal of Machine Learning Research"
    assert by["goodfellow2016deep"]["ENTRYTYPE"] == "book"
    assert "{computational {models}}" in by["lecun2015deep"]["abstract"]  # nested braces kept, LaTeX as-is
    assert by["guo2025deepseek"]["title"].startswith("DeepSeek-R1")        # paren-delimited, quoted values
    # Verbatim storage text, except entries that use file-local @string macros (expanded, field order kept).
    assert by["lecun2015deep"]["_text"] == by["lecun2015deep"]["_raw"] and by["lecun2015deep"]["_raw"].startswith("@article{lecun2015deep,")
    dropout = by["srivastava2014dropout"]["_text"]
    assert "journal = {Journal of Machine Learning Research}" in dropout
    assert dropout.index("author") < dropout.index("title") < dropout.index("journal")
    assert bibtex.parse_single(dropout)["journal"] == "Journal of Machine Learning Research"   # round-trips


def test_entry_refs_and_fields():
    by = {e["ID"]: e for e in bibtex.parse_bibtex(BIB) if "_error" not in e}
    refs = {k: bibtex.entry_to_ref(e) for k, e in by.items()}
    assert refs == {
        "kingma2014adam": ("arxiv", "1412.6980"), "vaswani2017attention": ("none", None),
        "srivastava2014dropout": ("none", None), "goodfellow2016deep": ("none", None),
        "lecun2015deep": ("doi", "10.1038/nature14539"), "guo2025deepseek": ("arxiv", "2501.12948"),
        "rao2020doi": ("arxiv", "2012.00001"),
    }
    f = bibtex.entry_paper_fields(by["lecun2015deep"])
    assert f["authors"] == ["Yann LeCun", "Yoshua Bengio", "Geoffrey Hinton"] and f["venue"] == "Nature"
    assert f["published_date"] == "2015" and f["url"] == "https://doi.org/10.1038/nature14539"
    assert "über nested braces" in f["abstract"]
    v = bibtex.entry_paper_fields(by["vaswani2017attention"])
    assert v["published_date"] == "2017-12" and v["title"] == "Attention Is All You Need"
    assert bibtex.entry_paper_fields(by["goodfellow2016deep"])["title"] == "Deep Learning"
    assert bibtex.entry_paper_fields(by["guo2025deepseek"])["authors"] == ["DeepSeek-AI", "Daya Guo"]
    assert bibtex.split_authors("{Barnes and Noble} and Smith, J.") == ["{Barnes and Noble}", "Smith, J."]


def test_parse_single_errors():
    with pytest.raises(ValueError, match="no BibTeX entry"):
        bibtex.parse_single("just text")
    with pytest.raises(ValueError, match="could not parse"):
        bibtex.parse_single("@article{, title={no key}}")
    assert bibtex.rewrite_key("@article( old ,\n title={x})", "new") == "@article(new,\n title={x})"


# ------------------------------------------------------------------------------------------------
# Generation
# ------------------------------------------------------------------------------------------------
def test_generate_arxiv_misc():
    pid = paper("1706.03762", authors=("Ashish Vaswani", "Laurens van der Maaten", "DeepSeek-AI", "Martin King Jr."),
                title="Attention & 100% of_it Is All You Need")
    text = bibtex.generate_entry(papers.get_paper(pid), "k")
    assert text == (
        "@misc{k,\n"
        "  title         = {Attention \\& 100\\% of\\_it Is All You Need},\n"
        "  author        = {Vaswani, Ashish and van der Maaten, Laurens and {DeepSeek-AI} and King, Jr., Martin},\n"
        "  year          = {2017},\n"
        "  eprint        = {1706.03762},\n"
        "  archivePrefix = {arXiv},\n"
        "  primaryClass  = {cs.CL},\n"
        "  url           = {https://arxiv.org/abs/1706.03762}\n"
        "}"
    )
    assert bibtex.parse_single(text)["eprint"] == "1706.03762"


def test_generate_with_venue_and_non_arxiv():
    conf = papers.get_paper(paper("1706.03762", venue="NeurIPS 2017", doi="10.5555/3295222"))
    e = bibtex.parse_single(bibtex.generate_entry(conf, "k"))
    assert e["ENTRYTYPE"] == "inproceedings" and e["booktitle"] == "NeurIPS" and e["doi"] == "10.5555/3295222"
    journal = papers.get_paper(paper(None, title="Deep learning", authors=("Yann LeCun",), date="2015",
                                     id="doi:10.1038/nature14539", venue="Nature", doi="10.1038/nature14539",
                                     url="https://doi.org/10.1038/nature14539"))
    e = bibtex.parse_single(bibtex.generate_entry(journal, "k"))
    assert e["ENTRYTYPE"] == "article" and e["journal"] == "Nature" and "eprint" not in e
    plain = papers.get_paper(paper(None, title="A blog post", authors=("Someone",), date=None, id="url:abc",
                                   url="https://example.com/post"))
    e = bibtex.parse_single(bibtex.generate_entry(plain, "k"))
    assert e["ENTRYTYPE"] == "misc" and e["url"] == "https://example.com/post" and "year" not in e


# ------------------------------------------------------------------------------------------------
# DBLP / arXiv resolution (respx)
# ------------------------------------------------------------------------------------------------
def search_hit(key: str, title: str, venue: str, year: str, type_: str, authors: list[str], doi: str | None = None):
    info = {"authors": {"author": [{"@pid": "x", "text": a} for a in authors] if len(authors) > 1
                        else {"@pid": "x", "text": authors[0]}},
            "title": title, "venue": venue, "year": year, "type": type_, "key": key}
    if doi:
        info["doi"] = doi
    return {"@score": "1", "info": info}


def search_json(*hits):
    return {"result": {"hits": {"@total": str(len(hits)), "hit": list(hits)}}}


CORR = search_hit("journals/corr/VaswaniSPUJGKP17", "Attention Is All You Need.", "CoRR", "2017",
                  "Informal and Other Publications", ["Ashish Vaswani", "Noam Shazeer"], "10.48550/ARXIV.1706.03762")
NIPS = search_hit("conf/nips/VaswaniSPUJGKP17", "Attention is All you Need.", "NIPS", "2017",
                  "Conference and Workshop Papers", ["Ashish Vaswani", "Noam Shazeer"])
NIPS_BIB = """@inproceedings{DBLP:conf/nips/VaswaniSPUJGKP17,
  author       = {Ashish Vaswani and Noam Shazeer},
  title        = {Attention is All you Need},
  booktitle    = {Advances in Neural Information Processing Systems 30},
  pages        = {5998--6008},
  year         = {2017}
}"""
ARXIV_BIB = """@misc{vaswani2023attentionneed,
      title={Attention Is All You Need},
      author={Ashish Vaswani and Noam Shazeer},
      year={2023},
      eprint={1706.03762},
      archivePrefix={arXiv},
      primaryClass={cs.CL},
      url={https://arxiv.org/abs/1706.03762},
}"""
ANUBIS = httpx.Response(202, text="<html><title>Making sure you&#39;re not a bot!</title>Anubis</html>",
                        headers={"content-type": "text/html; charset=utf-8"})


def sparql_json(rows: list[dict[str, str]]) -> dict:
    return {"head": {"vars": sorted({k for r in rows for k in r})},
            "results": {"bindings": [{k: {"type": "literal", "value": v} for k, v in r.items()} for r in rows]}}


def sparql_handler(request: httpx.Request) -> httpx.Response:
    q = request.url.params["query"]
    assert request.headers["accept"] == "application/sparql-results+json"
    if "?src_doi" in q:                   # candidates by the CoRR record's arXiv DOI
        assert "10.48550/ARXIV.1706.03762" in q and 'CONTAINS(LCASE(STR(?title)), "attention")' in q
        return httpx.Response(200, json=sparql_json([
            {"pub": "https://dblp.org/rec/journals/corr/VaswaniSPUJGKP17", "title": "Attention Is All You Need.",
             "venue": "CoRR", "year": "2017", "type": "http://purl.org/net/nknouf/ns/bibtex#Article",
             "doi": "https://doi.org/10.48550/ARXIV.1706.03762"},
            {"pub": "https://dblp.org/rec/conf/nips/VaswaniSPUJGKP17", "title": "Attention is All you Need.",
             "venue": "NIPS", "year": "2017", "type": "http://purl.org/net/nknouf/ns/bibtex#Inproceedings"},
            {"pub": "https://dblp.org/rec/conf/icml/Other18", "title": "Attention Augmented Things.",
             "venue": "ICML", "year": "2018", "type": "http://purl.org/net/nknouf/ns/bibtex#Inproceedings"},
        ]))
    assert "<https://dblp.org/rec/conf/nips/VaswaniSPUJGKP17> dblp:title ?title" in q
    base = {"title": "Attention is All you Need.", "type": "http://purl.org/net/nknouf/ns/bibtex#Inproceedings",
            "venue": "NIPS", "year": "2017", "pages": "5998-6008",
            "ee": "https://proceedings.neurips.cc/paper/2017/hash/3f5ee243-Abstract.html",
            "booktitle": "Advances in Neural Information Processing Systems 30: Annual Conference on NeurIPS 2017"}
    return httpx.Response(200, json=sparql_json([
        {**base, "ord": "2", "name": "Noam Shazeer"}, {**base, "ord": "1", "name": "Ashish Vaswani 0001"},
    ]))


def test_dblp_search_prefers_published_and_skips_corr():
    p = papers.get_paper(paper())
    with respx.mock(assert_all_called=True) as m:
        search = m.get(SEARCH).mock(return_value=httpx.Response(200, json=search_json(CORR, NIPS)))
        m.get("https://dblp.org/rec/conf/nips/VaswaniSPUJGKP17.bib").mock(return_value=httpx.Response(200, text=NIPS_BIB))
        res = bibtex.resolve_entry(p)
    assert res.source == "dblp" and res.venue == "NeurIPS 2017" and res.entry == NIPS_BIB
    params = search.calls[0].request.url.params
    assert params["q"] == "attention is all you need" and params["format"] == "json" and params["h"] == "5"
    assert "research-assist" in search.calls[0].request.headers["user-agent"]


def test_dblp_bot_check_falls_back_to_sparql_and_cools_down():
    p = papers.get_paper(paper())
    with respx.mock(assert_all_called=True) as m:
        search = m.get(SEARCH).mock(return_value=ANUBIS)
        m.get(SPARQL).mock(side_effect=sparql_handler)
        res = bibtex.resolve_entry(p)
        assert res.source == "dblp" and res.venue == "NeurIPS 2017" and not res.dblp_unavailable
        e = bibtex.parse_single(res.entry)
        assert e["ID"] == "DBLP:conf/nips/VaswaniSPUJGKP17" and e["pages"] == "5998--6008"
        assert e["author"] == "Ashish Vaswani and Noam Shazeer"           # ordered, disambiguation number dropped
        assert e["booktitle"].startswith("Advances in Neural Information Processing Systems 30")
        assert e["biburl"] == "https://dblp.org/rec/conf/nips/VaswaniSPUJGKP17.bib"
        bibtex._cache.clear()                                              # keep the cooldown, drop caches
        bibtex.resolve_entry(p)
        assert search.call_count == 1                                       # search API skipped while cooling down


def test_only_corr_on_dblp_uses_arxiv_entry():
    p = papers.get_paper(paper())
    with respx.mock(assert_all_called=True) as m:
        m.get(SEARCH).mock(return_value=httpx.Response(200, json=search_json(CORR)))
        m.get("https://arxiv.org/bibtex/1706.03762").mock(return_value=httpx.Response(200, text=ARXIV_BIB))
        res = bibtex.resolve_entry(p)
    assert res.source == "arxiv" and res.entry == ARXIV_BIB and res.venue is None
    assert "DBLP: no published (non-CoRR) version matches the title" in res.notes


def test_best_hit_needs_title_and_first_author():
    p = papers.get_paper(paper(authors=("Somebody Else",)))

    def hit(key: str, title: str, authors: list[str], venue: str = "ICML") -> bibtex.DblpHit:
        return bibtex.DblpHit(key=key, title=title, venue=venue, year="2017", type="Conference and Workshop Papers",
                              authors=authors)

    assert bibtex.best_dblp_hit(p, [hit("a", "Attention is all you need", ["Ashish Vaswani"])]) is None
    assert bibtex.best_dblp_hit(p, [hit("b", "Attention is not explanation", ["Somebody Else"])]) is None
    assert bibtex.best_dblp_hit(p, [hit("c", "Attention is all you need", ["Somebody Else"], venue="CoRR")]) is None
    best = bibtex.best_dblp_hit(p, [hit("d", "Attention is all you need!", ["S. Else", "Somebody Else"]),
                                    hit("e", "Attention Is All You Need.", ["Somebody Else"])])
    assert best is not None and best.key in ("d", "e")


def test_fallback_chain_to_generated():
    p = papers.get_paper(paper())
    with respx.mock(assert_all_called=True) as m:
        m.get(SEARCH).mock(return_value=httpx.Response(503))
        m.get("https://arxiv.org/bibtex/1706.03762").mock(side_effect=httpx.ConnectError("down"))
        res = bibtex.resolve_entry(p)
    assert res.source == "generated" and res.dblp_unavailable
    assert any("DBLP unavailable" in n for n in res.notes) and any("arXiv BibTeX unavailable" in n for n in res.notes)
    assert bibtex.parse_single(res.entry)["eprint"] == "1706.03762"


def test_non_arxiv_without_dblp_match_is_generated():
    p = papers.get_paper(paper(None, title="A Workshop Note on Things", authors=("Jane Roe",), date="2021",
                               id="bib:roe2021workshop"))
    with respx.mock(assert_all_called=True) as m:
        m.get(SEARCH).mock(return_value=httpx.Response(200, json=search_json()))
        res = bibtex.resolve_entry(p)
    assert res.source == "generated" and bibtex.parse_single(res.entry)["ENTRYTYPE"] == "misc"


R1_TITLE = "DeepSeek-R1: Incentivizing Reasoning Capability in LLMs via Reinforcement Learning"
R1_ARXIV_BIB = """@misc{deepseekai2026deepseekr1incentivizingreasoningcapability,
      title={DeepSeek-R1: Incentivizing Reasoning Capability in LLMs via Reinforcement Learning},
      author={DeepSeek-AI and Daya Guo and Dejian Yang},
      year={2026},
      eprint={2501.12948},
      archivePrefix={arXiv},
      primaryClass={cs.CL},
      doi={https://doi.org/10.1038/s41586-025-09422-z},
      url={https://arxiv.org/abs/2501.12948},
}"""
NATURE = "https://dblp.org/rec/journals/nature/GuoYZSWZXZMBZY025"
ARTICLE = "http://purl.org/net/nknouf/ns/bibtex#Article"


def r1_sparql(request: httpx.Request) -> httpx.Response:
    """DBLP as it is: the Nature version has another title, so only its DOI finds it."""
    q = request.url.params["query"]
    if "?src_doi" in q:
        return httpx.Response(200, json=sparql_json([
            {"pub": "https://dblp.org/rec/journals/corr/abs-2501-12948", "title": R1_TITLE + ".", "venue": "CoRR",
             "year": "2025", "type": ARTICLE, "doi": "https://doi.org/10.48550/ARXIV.2501.12948"}]))
    if "VALUES ?doi" in q:
        assert "<https://doi.org/10.1038/S41586-025-09422-Z>" in q
        return httpx.Response(200, json=sparql_json([
            {"pub": NATURE, "title": "DeepSeek-R1 incentivizes reasoning in LLMs through reinforcement learning.",
             "venue": "Nat.", "year": "2025", "type": ARTICLE}]))
    assert f"<{NATURE}> dblp:title ?title" in q
    base = {"title": "DeepSeek-R1 incentivizes reasoning in LLMs through reinforcement learning.", "type": ARTICLE,
            "venue": "Nat.", "journal": "Nat.", "volume": "645", "number": "8081", "year": "2025",
            "pages": "633-638", "doi": "https://doi.org/10.1038/S41586-025-09422-Z"}
    return httpx.Response(200, json=sparql_json([{**base, "ord": "1", "name": "Daya Guo"},
                                                 {**base, "ord": "2", "name": "Dejian Yang"}]))


def test_publisher_doi_in_arxiv_entry_finds_the_published_version():
    p = papers.get_paper(paper("2501.12948", title=R1_TITLE, authors=("DeepSeek-AI", "Daya Guo"), date="2025-01-22"))
    with respx.mock(assert_all_called=True) as m:
        m.get(SEARCH).mock(return_value=ANUBIS)
        sparql = m.get(SPARQL).mock(side_effect=r1_sparql)
        m.get("https://arxiv.org/bibtex/2501.12948").mock(return_value=httpx.Response(200, text=R1_ARXIV_BIB))
        res = bibtex.resolve_entry(p)
    assert res.source == "dblp" and res.venue == "Nature 2025" and res.doi is None
    assert res.notes == ["DBLP: no published (non-CoRR) version matches the title",
                         "DBLP: journals/nature/GuoYZSWZXZMBZY025 (Nature 2025), matched by DOI 10.1038/s41586-025-09422-z"]
    e = bibtex.parse_single(res.entry)
    assert e["ENTRYTYPE"] == "article" and e["journal"] == "Nat." and e["volume"] == "645"
    assert e["doi"] == "10.1038/S41586-025-09422-Z" and e["pages"] == "633--638"
    assert sparql.call_count == 3

    pid = p["id"]
    bibtex.store_entry(pid, res.entry, res.source)
    row = papers.get_paper(pid)
    assert row["doi"] == "10.1038/s41586-025-09422-z" and row["bibtex_source"] == "dblp"


def test_publisher_doi_without_dblp_record_keeps_arxiv_entry():
    p = papers.get_paper(paper("2501.12948", title=R1_TITLE, authors=("DeepSeek-AI",), date="2025-01-22"))
    with respx.mock(assert_all_called=True) as m:
        m.get(SEARCH).mock(return_value=httpx.Response(200, json=search_json()))
        m.get(SPARQL).mock(return_value=httpx.Response(200, json=sparql_json([])))
        m.get("https://arxiv.org/bibtex/2501.12948").mock(return_value=httpx.Response(200, text=R1_ARXIV_BIB))
        res = bibtex.resolve_entry(p)
    assert res.source == "arxiv" and res.entry == R1_ARXIV_BIB and res.doi == "10.1038/s41586-025-09422-z"


def test_paper_doi_is_looked_up_first():
    p = papers.get_paper(paper("2501.12948", title=R1_TITLE, authors=("DeepSeek-AI",), doi="10.1038/S41586-025-09422-Z"))
    with respx.mock(assert_all_called=True) as m:
        sparql = m.get(SPARQL).mock(side_effect=r1_sparql)
        res = bibtex.resolve_entry(p)                                     # no title search, no arXiv request
    assert res.source == "dblp" and res.venue == "Nature 2025" and sparql.call_count == 2


def test_arxiv_doi_is_not_a_publisher_doi():
    assert bibtex.publisher_doi("10.48550/arXiv.1706.03762") is None and bibtex.publisher_doi(None) is None
    assert bibtex.publisher_doi(" 10.1038/X ") == "10.1038/x"
    pid = paper("2401.00001", title="Some Paper", authors=("Jane Roe",))
    bibtex.store_entry(pid, "@misc{x, title={Some Paper}, author={Jane Roe}, year={2024}, "
                            "doi={10.48550/arXiv.2401.00001}}", "arxiv")
    assert papers.get_paper(pid)["doi"] is None


def test_throttles(quiet):
    with respx.mock as m:
        m.get(SEARCH).mock(return_value=httpx.Response(200, json=search_json()))
        bibtex.dblp_search("first title words here")
        bibtex.dblp_search("second title words here")
        m.get("https://arxiv.org/bibtex/1706.03762").mock(return_value=httpx.Response(200, text=ARXIV_BIB))
        import time
        arxiv._last_request_at = time.monotonic()
        assert bibtex._arxiv_bibtex("1706.03762") == ARXIV_BIB
        assert bibtex._arxiv_bibtex("1706.03762") == ARXIV_BIB              # cached: no second request
        assert m.routes[1].call_count == 1
    assert len(quiet["dblp"]) == 1 and 0.5 < quiet["dblp"][0] <= bibtex.DBLP_MIN_INTERVAL_S
    assert len(quiet["arxiv"]) == 1 and 2.5 < quiet["arxiv"][0] <= arxiv.MIN_INTERVAL_S


# ------------------------------------------------------------------------------------------------
# Export
# ------------------------------------------------------------------------------------------------
def test_export_sorted_deterministic_and_generates_missing(fills):
    a = paper("1706.03762")
    b = paper("2501.12948", title="DeepSeek-R1", authors=("Daya Guo",), date="2025-01-22")
    c = paper(None, title="Deep learning", authors=("Yann LeCun",), date="2015", id="doi:10.1038/nature14539")
    bibtex.store_entry(c, "@article{lecun2015deep, title={Deep learning}, journal={Nature}}", "imported")
    out = bibtex.export_bib([b, a, c, "missing", a], "Exported by Research Assist 2026-12-08 — project {RL}")
    assert out.startswith("@comment{Exported by Research Assist 2026-12-08 — project (RL)}\n\n")
    keys = re.findall(r"^@\w+\{([^,\s{}]+),", out, flags=re.M)
    assert keys == ["guo2025deepseek", "lecun2015deep", "vaswani2017attention"]
    assert "@article{lecun2015deep, title={Deep learning}, journal={Nature}}" in out   # verbatim
    assert fills == [[b, a]]                                    # generated on the fly → queued for bibtex_fill
    assert papers.get_paper(a)["bibtex_source"] == "generated"
    assert bibtex.export_bib([a, b, c], "Exported by Research Assist 2026-12-08 — project (RL)") == out
    assert fills == [[b, a]]                                    # nothing new to generate
    assert out.endswith("}\n")
    for e in bibtex.parse_bibtex(out):
        assert "_error" not in e


# ------------------------------------------------------------------------------------------------
# Job: bibtex_fill
# ------------------------------------------------------------------------------------------------
def _project_with(*pids: str) -> int:
    now = db.now_iso()
    c = db.conn()
    pid = c.execute("INSERT INTO projects(name, slug, created_at, updated_at) VALUES ('P', 'p', ?, ?)",
                    (now, now)).lastrowid
    for p in pids:
        c.execute("INSERT INTO project_papers(project_id, paper_id, role, added_at) VALUES (?, ?, 'cite', ?)",
                  (pid, p, now))
    return int(pid)


def test_fill_job_resolves_project_papers_and_respects_user():
    a = paper("1706.03762")
    b = paper("2501.12948", title="DeepSeek-R1: Incentivizing Reasoning", authors=("Daya Guo",), date="2025-01-22")
    u = paper("2612.00001", title="User edited paper", authors=("Ann Lee",), date="2026-12-01")
    paper("2612.00002", title="Not in any project", authors=("Bo Li",))
    bibtex.store_entry(u, "@misc{mine, title={Mine}}", "user")
    _project_with(a, b, u)
    with respx.mock(assert_all_called=False) as m:
        def search(request: httpx.Request) -> httpx.Response:
            q = request.url.params["q"]
            return httpx.Response(200, json=search_json(CORR, NIPS) if q.startswith("attention") else search_json())
        m.get(SEARCH).mock(side_effect=search)
        m.get("https://dblp.org/rec/conf/nips/VaswaniSPUJGKP17.bib").mock(return_value=httpx.Response(200, text=NIPS_BIB))
        m.get("https://arxiv.org/bibtex/2501.12948").mock(return_value=httpx.Response(
            200, text=ARXIV_BIB.replace("1706.03762", "2501.12948").replace("vaswani2023attentionneed", "x")))
        job = jobs.get_job(jobs.submit("bibtex_fill"))
    assert job["status"] == "succeeded", (job["error"], job["log"])
    assert job["result"] == {"dblp": 1, "arxiv": 1, "generated": 0, "skipped": 0, "failed": 0, "papers": 2}
    assert "resolving 1/2" in job["log"] and "done: 1 from DBLP, 1 from arXiv, 0 generated" in job["progress"]
    ra, rb, ru = (papers.get_paper(x) for x in (a, b, u))
    assert ra["bibtex_source"] == "dblp" and ra["venue"] == "NeurIPS 2017"
    assert ra["bibtex"].startswith("@inproceedings{vaswani2017attention,")
    assert rb["bibtex_source"] == "arxiv" and rb["bibtex"].startswith("@misc{guo2025deepseek,")
    assert ru["bibtex"] == "@misc{lee2026user, title={Mine}}" and ru["bibtex_source"] == "user"
    again = jobs.get_job(jobs.submit("bibtex_fill"))
    assert again["result"]["papers"] == 0 and "already has" in again["progress"]


def test_fill_job_generated_retry_window_and_dblp_breaker():
    ids = [paper(f"2612.0000{n}", title=f"Paper number {n} about things", authors=("Ann Lee",)) for n in range(3)]
    _project_with(*ids)
    with respx.mock(assert_all_called=False) as m:
        search = m.get(SEARCH).mock(return_value=httpx.Response(500))
        m.get(url__regex=r"https://arxiv\.org/bibtex/.*").mock(return_value=httpx.Response(404))
        job = jobs.get_job(jobs.submit("bibtex_fill"))
    assert job["result"]["generated"] == 3 and search.call_count == 2          # breaker after 2 DBLP failures
    assert "DBLP is unavailable" in job["log"]
    assert bibtex.fill_candidates() == []                                       # generated: retried later
    assert sorted(bibtex.fill_candidates(force=True)) == sorted(ids)
    state = db.get_kv(bibtex.FILL_ATTEMPTS_KEY)
    state = {k: "2000-01-01T00:00:00Z" for k in state}
    db.set_kv(bibtex.FILL_ATTEMPTS_KEY, state)
    assert sorted(bibtex.fill_candidates()) == sorted(ids)                      # retry window passed


# ------------------------------------------------------------------------------------------------
# Paper BibTeX routes
# ------------------------------------------------------------------------------------------------
def test_paper_bibtex_routes(client):
    a = paper("1706.03762")
    paper("hep-th/9901001", title="Old style paper", authors=("Ed Witten",), date="1999-01-01")
    r = client.get("/api/papers/1706.03762v2/bibtex")
    assert r.status_code == 200
    body = r.json()
    assert body["cite_key"] == "vaswani2017attention" and body["source"] == "generated" and body["paper_id"] == a
    assert body["bibtex"].startswith("@misc{vaswani2017attention,")
    assert client.get("/api/papers/hep-th/9901001/bibtex").json()["cite_key"] == "witten1999old"
    assert client.get("/api/papers/nope/bibtex").status_code == 404

    r = client.put("/api/papers/1706.03762/bibtex", json={"cite_key": "vaswani17", "bibtex": "@article{zzz, title={Mine}, doi={10.1/X}}"})
    assert r.status_code == 200, r.text
    assert r.json() == {"paper_id": a, "cite_key": "vaswani17", "bibtex": "@article{vaswani17, title={Mine}, doi={10.1/X}}",
                        "source": "user", "venue": None, "doi": "10.1/x"}
    assert client.put("/api/papers/hep-th/9901001/bibtex", json={"cite_key": "VASWANI17"}).status_code == 409
    bad = client.put("/api/papers/1706.03762/bibtex", json={"bibtex": "@article{x, title = {unclosed}"})
    assert bad.status_code == 422 and "never closed" in bad.json()["detail"]
    assert client.put("/api/papers/1706.03762/bibtex", json={"cite_key": "has space"}).status_code == 422
    assert papers.get_paper(a)["cite_key"] == "vaswani17"                       # failed edits changed nothing

    # Refresh keeps user entries; otherwise re-resolves.
    assert client.post("/api/papers/1706.03762/bibtex/refresh").json()["source"] == "user"
    with respx.mock(assert_all_called=False) as m:
        m.get(SEARCH).mock(return_value=httpx.Response(200, json=search_json()))
        m.get("https://arxiv.org/bibtex/hep-th/9901001").mock(return_value=httpx.Response(
            200, text="@misc{w, title={Old style paper}, eprint={hep-th/9901001}}"))
        r = client.post("/api/papers/hep-th/9901001/bibtex/refresh")
    assert r.status_code == 200 and r.json()["source"] == "arxiv"
    assert r.json()["bibtex"] == "@misc{witten1999old, title={Old style paper}, eprint={hep-th/9901001}}"
    detail = client.get("/api/papers/hep-th/9901001").json()
    assert detail["cite_key"] == "witten1999old" and json.dumps(detail)
