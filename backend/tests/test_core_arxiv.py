"""arxiv.py: id normalisation, Atom parsing, batching, throttling, retries, title search (no network)."""

from __future__ import annotations

import httpx
import pytest
import respx

from research_assist import arxiv

FIXTURE_IDS = ("2501.12948", "2611.30325", "2612.08461")


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    """Record sleeps instead of sleeping; start each test with a fresh throttle."""
    sleeps: list[float] = []
    monkeypatch.setattr(arxiv, "_sleep", sleeps.append)
    monkeypatch.setattr(arxiv, "_last_request_at", 0.0)
    return sleeps


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2501.12948", "2501.12948"),
        ("2501.12948v2", "2501.12948"),
        ("  arXiv:2501.12948v2 [cs.CL] ", "2501.12948"),
        ("ARXIV: 2501.12948", "2501.12948"),
        ("https://arxiv.org/abs/2501.12948v2", "2501.12948"),
        ("http://export.arxiv.org/abs/2501.12948", "2501.12948"),
        ("https://arxiv.org/pdf/2501.12948v1.pdf", "2501.12948"),
        ("arxiv.org/pdf/2501.12948", "2501.12948"),
        ("https://arxiv.org/html/2501.12948v2#S3", "2501.12948"),
        ("https://www.alphaxiv.org/abs/2501.12948?utm_source=x", "2501.12948"),
        ("alphaxiv.org/overview/2501.12948v3", "2501.12948"),
        ("https://huggingface.co/papers/2501.12948", "2501.12948"),
        ("10.48550/arXiv.2501.12948", "2501.12948"),
        ("https://doi.org/10.48550/arXiv.2501.12948", "2501.12948"),
        ("0704.0001", "0704.0001"),
        ("hep-th/9901001", "hep-th/9901001"),
        ("hep-th/9901001v2", "hep-th/9901001"),
        ("math.GT/0309136", "math/0309136"),
        ("cond-mat.mes-hall/0101001v1", "cond-mat/0101001"),
        ("https://arxiv.org/abs/hep-th/9901001v1", "hep-th/9901001"),
        ("arXiv preprint arXiv:2501.12948, 2025", "2501.12948"),
        ("DeepSeek-R1 (https://arxiv.org/abs/2501.12948)", "2501.12948"),
        # not arXiv
        ("", None),
        ("Llama 3.1 technical report", None),
        ("2513.12345", None),               # month 13
        ("1234.5678", None),
        ("foo/1234567", None),              # unknown archive
        ("https://openreview.net/forum?id=abc", None),
        ("https://www.alphaxiv.org/abs/8f3a3c1e-1d2b-4c5d-9e8f-0a1b2c3d4e5f", None),
        ("10.1145/3442188.3445922", None),
    ],
)
def test_normalize_arxiv_id(text, expected):
    assert arxiv.normalize_arxiv_id(text) == expected


def test_parse_feed_fixture(fixture_text):
    metas = {m.arxiv_id: m for m in arxiv.parse_feed(fixture_text("arxiv_query.xml"))}
    assert set(metas) == set(FIXTURE_IDS)
    r1 = metas["2501.12948"]
    assert r1.title == "DeepSeek-R1: Incentivizing Reasoning Capability in LLMs via Reinforcement Learning"
    assert r1.authors[0] == "DeepSeek-AI" and len(r1.authors) > 100
    assert r1.published_date == "2025-01-22" and r1.updated_date == "2026-01-04"
    assert r1.categories[:3] == ["cs.CL", "cs.AI", "cs.LG"]
    assert r1.abs_url == "https://arxiv.org/abs/2501.12948"
    assert r1.pdf_url == "https://arxiv.org/pdf/2501.12948"
    assert "\n" not in r1.abstract and r1.abstract.startswith("General reasoning")


def test_parse_feed_skips_error_entries():
    xml = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
      <entry><id>http://arxiv.org/api/errors#incorrect_id_format_for_bogus</id><title>Error</title>
      <summary>incorrect id format for bogus</summary></entry>
      <entry><id>http://arxiv.org/abs/2501.00001v1</id><title></title></entry></feed>"""
    assert arxiv.parse_feed(xml) == []
    with pytest.raises(arxiv.ArxivError):
        arxiv.parse_feed("<not xml")


@respx.mock
def test_fetch_metadata_batches_and_throttles(fixture_text, no_wait):
    seen: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["user-agent"] == arxiv.USER_AGENT
        ids = request.url.params["id_list"].split(",")
        seen.append(ids)
        return httpx.Response(200, text=fixture_text("arxiv_query.xml"))

    respx.get(arxiv.API_URL).mock(side_effect=handler)
    wanted = [f"2501.{n:05d}" for n in range(150)] + ["2501.12948v2", "arXiv:2611.30325", "not an id"]
    out = arxiv.fetch_metadata(wanted)
    assert [len(b) for b in seen] == [100, 52]
    assert "2501.12948" in seen[1] and "2611.30325" in seen[1]      # normalised before requesting
    assert set(out) == {"2501.12948", "2611.30325"}                  # only requested ids are returned
    # the second request waited for the 3 s interval
    assert no_wait and max(no_wait) > 2.0


@respx.mock
def test_fetch_metadata_retries_5xx_then_succeeds(fixture_text, no_wait):
    route = respx.get(arxiv.API_URL).mock(side_effect=[
        httpx.Response(503, text="busy"),
        httpx.ConnectTimeout("slow"),
        httpx.Response(200, text=fixture_text("arxiv_query.xml")),
    ])
    out = arxiv.fetch_metadata(list(FIXTURE_IDS))
    assert route.call_count == 3
    assert set(out) == set(FIXTURE_IDS)
    assert arxiv.BACKOFF_S in no_wait and arxiv.BACKOFF_S * 2 in no_wait


@respx.mock
def test_fetch_metadata_gives_up_after_retries():
    route = respx.get(arxiv.API_URL).mock(return_value=httpx.Response(502))
    with pytest.raises(arxiv.ArxivError, match="HTTP 502"):
        arxiv.fetch_metadata(["2501.12948"])
    assert route.call_count == arxiv.MAX_RETRIES + 1


@respx.mock
def test_fetch_metadata_4xx_is_not_retried():
    route = respx.get(arxiv.API_URL).mock(return_value=httpx.Response(400))
    with pytest.raises(arxiv.ArxivError, match="HTTP 400"):
        arxiv.fetch_metadata(["2501.12948"])
    assert route.call_count == 1


def test_fetch_metadata_empty_input_makes_no_request():
    assert arxiv.fetch_metadata([]) == {}
    assert arxiv.fetch_metadata(["nonsense"]) == {}


@respx.mock
def test_search_title_accepts_close_match_only(fixture_text):
    route = respx.get(arxiv.API_URL).mock(return_value=httpx.Response(200, text=fixture_text("arxiv_query.xml")))
    hit = arxiv.search_title('verifiable on-policy "distillation"')
    assert hit is not None and hit.arxiv_id == "2611.30325"
    query = route.calls[0].request.url.params["search_query"]
    assert query == 'ti:"verifiable on policy distillation"'
    assert arxiv.search_title("Verifiable distillation of policies") is None
    assert arxiv.search_title("!!!") is None


def test_title_similarity():
    assert arxiv.title_similarity("DeepSeek-R1: Incentivizing", "deepseek r1 incentivizing") == 1.0
    assert arxiv.title_similarity("Attention is all you need", "Attention is not all you need") < 1.0


@pytest.mark.live
def test_live_fetch_metadata():
    out = arxiv.fetch_metadata(["2501.12948", "hep-th/9901001"])
    assert out["2501.12948"].title.startswith("DeepSeek-R1")
    assert "hep-th/9901001" in out
