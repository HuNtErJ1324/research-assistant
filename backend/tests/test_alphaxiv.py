"""alphaxiv.py: tool relay (call_tools), discover parsing, discovery/feeds cache, overview, ask job."""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from synthetic_library import FOR_YOU, LARGE_FOLDER_NAME, LARGE_FOLDER_SIZE, N_FOLDERS, PRIVATE_B, PRIVATE_C
from test_alphaxiv_support import Bridge, requested_calls

from research_assist import alphaxiv, arxiv, claude_cli, db, jobs, papers
from research_assist.claude_cli import ALPHAXIV_PREFIX, ClaudeRun, ToolCall

LL = ALPHAXIV_PREFIX + "list_library"
DP = ALPHAXIV_PREFIX + "discover_papers"

PREVIEW = ("<persisted-output>\nOutput too large (151.4KB). Full output saved to: /x/tool-results/toolu_1.json\n\n"
           "Preview (first 2KB):\n" + "Preprint\nA NEW PAPER WITHOUT A REPORT\n" * 60 + "\n...\n</persisted-output>")


@pytest.fixture(autouse=True)
def no_side_jobs(monkeypatch):
    """Keep tests hermetic: no outbox pushes or chained jobs triggered from here."""
    monkeypatch.setattr(papers, "submit_outbox", lambda: None)


def run_with(*calls: ToolCall, ok: bool = True, mcp: dict | None = None, error: str | None = None) -> ClaudeRun:
    return ClaudeRun(ok=ok, tool_calls=list(calls), mcp_status=mcp if mcp is not None else {"claude.ai Alphaxiv": "connected"},
                     error=error, result_text="DONE")


def tc(name: str, args: dict, result: str | None = "ok", is_error: bool = False, id: str | None = None) -> ToolCall:
    full = name if name.startswith(ALPHAXIV_PREFIX) else ALPHAXIV_PREFIX + name
    return ToolCall(id=id or f"{name}-{json.dumps(args, sort_keys=True)}", name=full, input=args,
                    result_text=result, is_error=is_error)


def add_paper(pid: str, status: str = "to_read", **extra) -> str:
    fields = {"arxiv_id": pid, "title": f"Paper {pid}", "source": "manual", **extra}
    return papers.upsert_paper(fields, origin="ui", status=status)[0]


# ------------------------------------------------------------------------------------------------
# call_tools
# ------------------------------------------------------------------------------------------------
def test_call_tools_one_session_aligned_results(fake_claude):
    bridge = Bridge(fake_claude, get_hot_feed=lambda a: f'{{"n":{a["limit"]}}}',
                    get_paper_content=lambda a: "report for " + a["url"])
    calls = [("get_hot_feed", {"limit": 5}), ("get_paper_content", {"url": "https://arxiv.org/abs/2501.12948"}),
             ("get_hot_feed", {"limit": 5}), ("get_hot_feed", {"limit": 7})]
    out = alphaxiv.call_tools(calls)
    assert [t.result_text for t in out] == ['{"n":5}', "report for https://arxiv.org/abs/2501.12948", '{"n":5}', '{"n":7}']
    assert len(fake_claude.calls) == 1
    kw = fake_claude.calls[0]
    assert kw["model"] == "haiku"
    assert kw["allowed_tools"] == [ALPHAXIV_PREFIX + "get_hot_feed", ALPHAXIV_PREFIX + "get_paper_content"]
    # identical requests are made once
    assert len(bridge.sessions[0]) == 3
    assert kw["max_turns"] == 4 + 2 * 3
    assert "select:" + ALPHAXIV_PREFIX + "get_hot_feed," + ALPHAXIV_PREFIX + "get_paper_content" in kw["prompt"]
    assert "parallel" in kw["prompt"] and "DONE" in kw["prompt"]


def test_call_tools_uses_bridge_model_setting(fake_claude):
    db.update_settings({"bridge_model": "claude-haiku-5-5"})
    Bridge(fake_claude, get_hot_feed="{}")
    alphaxiv.call_tool("get_hot_feed", {"limit": 1})
    assert fake_claude.calls[0]["model"] == "claude-haiku-5-5"


def test_call_tools_retries_missing_calls_once(fake_claude):
    bridge = Bridge(fake_claude, get_hot_feed="hot", get_for_you_feed="fy")
    bridge.skip = {"get_for_you_feed"}
    out = alphaxiv.call_tools([("get_hot_feed", {"limit": 3}), ("get_for_you_feed", {"limit": 3})])
    assert [t.result_text for t in out] == ["hot", "fy"]
    assert len(bridge.sessions) == 2
    assert [n for n, _ in bridge.sessions[1]] == [ALPHAXIV_PREFIX + "get_for_you_feed"]  # only the missing one


def test_call_tools_rejects_wrong_arguments_and_tolerates_extra_keys(fake_claude, caplog):
    # first session: wrong limit for one call, extra key for the other; retry: correct call
    fake_claude.queue(run_with(tc("get_hot_feed", {"limit": 30}, "wrong"),
                               tc("get_for_you_feed", {"limit": 3, "extra": True}, "fy")))
    fake_claude.queue(run_with(tc("get_hot_feed", {"limit": 3}, "right", id="x2")))
    out = alphaxiv.call_tools([("get_hot_feed", {"limit": 3}), ("get_for_you_feed", {"limit": 3})])
    assert [t.result_text for t in out] == ["right", "fy"]
    assert "extra" in caplog.text and "unrequested" in caplog.text
    assert len(requested_calls(fake_claude.calls[1]["prompt"])) == 1


def test_call_tools_type_strict_comparison(fake_claude):
    # true must not match 1; 4.0 matches 4
    fake_claude.queue(run_with(tc("list_library", {"include_papers": 1}, "{}"), tc("discover_papers", {"difficulty": 4.0}, "d")))
    fake_claude.queue(run_with(tc("list_library", {"include_papers": True}, '{"folders":[]}', id="b")))
    out = alphaxiv.call_tools([("list_library", {"include_papers": True}), ("discover_papers", {"difficulty": 4})])
    assert [t.result_text for t in out] == ['{"folders":[]}', "d"]


def test_call_tools_still_missing_raises_or_reports(fake_claude):
    fake_claude.handler = lambda prompt, **kw: run_with(ok=False, error="claude run ended with error_max_turns")
    fake_claude.queue(run_with(tc("get_hot_feed", {"limit": 99}, "wrong")))  # first: wrong call
    with pytest.raises(alphaxiv.AlphaxivError, match="did not make the requested call get_hot_feed"):
        alphaxiv.call_tools([("get_hot_feed", {"limit": 3})])
    assert len(fake_claude.calls) == 2
    out = alphaxiv.call_tools([("get_hot_feed", {"limit": 3})], strict=False)
    assert out[0].is_error and "did not make" in out[0].result_text


def test_call_tools_tool_error(fake_claude):
    fake_claude.queue(run_with(tc("get_paper_content", {"url": "u"}, "Paper not found: u", is_error=True)))
    with pytest.raises(alphaxiv.AlphaxivToolError, match="Paper not found"):
        alphaxiv.call_tools([("get_paper_content", {"url": "u"})])
    assert len(fake_claude.calls) == 1  # tool errors are not retried
    fake_claude.queue(run_with(tc("get_paper_content", {"url": "u"}, "Paper not found: u", is_error=True)))
    out = alphaxiv.call_tools([("get_paper_content", {"url": "u"})], strict=False)
    assert out[0].is_error and out[0].result_text == "Paper not found: u"


def test_call_tools_prefers_successful_duplicate(fake_claude):
    fake_claude.queue(run_with(tc("get_hot_feed", {"limit": 3}, "oops", is_error=True, id="a"),
                               tc("get_hot_feed", {"limit": 3}, "good", id="b")))
    assert alphaxiv.call_tool("get_hot_feed", {"limit": 3}) == "good"


@pytest.mark.parametrize("mcp,error,expect", [
    ({"claude.ai Alphaxiv": "needs-auth"}, None, "connector status: needs-auth"),
    ({}, "claude run ended with error_during_execution: Invalid API key", "Invalid API key"),
    ({"claude.ai Alphaxiv": "failed"}, None, "connector status: failed"),
])
def test_call_tools_connector_unavailable(fake_claude, mcp, error, expect):
    fake_claude.queue(run_with(ok=error is None, mcp=mcp, error=error))
    with pytest.raises(alphaxiv.AlphaxivUnavailable) as ei:
        alphaxiv.call_tools([("list_library", {"include_papers": True})])
    msg = str(ei.value)
    assert msg.startswith("alphaXiv connector unavailable to the agent harness on this server") and expect in msg
    assert len(fake_claude.calls) == 1  # no pointless retry


def test_call_tools_claude_missing(fake_claude):
    fake_claude.queue(claude_cli.ClaudeError("claude CLI not found ('claude'); set RA_CLAUDE_BIN"))
    with pytest.raises(alphaxiv.AlphaxivUnavailable, match="RA_CLAUDE_BIN"):
        alphaxiv.call_tool("get_hot_feed", {"limit": 1})


def test_call_tools_busy(fake_claude):
    fake_claude.queue(claude_cli.ClaudeBusy("claude is busy: 2 runs are already in progress"))
    with pytest.raises(alphaxiv.AlphaxivBusy, match="claude is busy") as ei:
        alphaxiv.call_tool("get_hot_feed", {"limit": 1}, slot_wait_s=5)
    assert isinstance(ei.value, alphaxiv.AlphaxivUnavailable)
    assert fake_claude.calls[0]["slot_wait_s"] == 5 and len(fake_claude.calls) == 1


def test_slot_wait_short_on_request_paths_default_elsewhere(fake_claude, fixture_text, monkeypatch):
    Bridge(fake_claude, get_paper_content=fixture_text("get_paper_content.md"),
           discover_papers=fixture_text("discover_papers.txt"), get_hot_feed='{"papers":[]}')
    alphaxiv.get_overview(add_paper("2501.12948"))
    alphaxiv.discover_cached("on-policy distillation")
    alphaxiv.feed_cached("hot", 5)
    alphaxiv.list_library()   # background (sync job): the default wait, half its timeout
    waits = [c["slot_wait_s"] for c in fake_claude.calls]
    assert waits == [alphaxiv.INTERACTIVE_SLOT_WAIT_S] * 3 + [None]


def test_call_tools_never_returns_a_persisted_preview(fake_claude):
    """The raw output was missing from the stream, so only the CLI's preview arrived."""
    fake_claude.handler = lambda prompt, **kw: run_with(tc("list_library", {"include_papers": True}, PREVIEW))
    with pytest.raises(alphaxiv.AlphaxivError, match="too large") as ei:
        alphaxiv.list_library()
    assert type(ei.value) is alphaxiv.AlphaxivError
    out = alphaxiv.call_tools([("list_library", {"include_papers": True})], strict=False)
    assert out[0].is_error and "too large" in out[0].result_text


def test_call_tools_empty():
    assert alphaxiv.call_tools([]) == []


def test_list_library_from_recorded_stream(fake_claude, stream_fixture):
    fake_claude.queue(stream_fixture("stream_list_library.jsonl"))
    data = alphaxiv.list_library()
    assert len(data["folders"]) == N_FOLDERS
    assert {f["type"] for f in data["folders"]} >= {"default-to-read", "default-reading", "default-completed"}


def test_multi_calls_from_recorded_stream(fake_claude, stream_fixture):
    """Real stream: mcp_servers was empty at init (status unknown) but the calls were made."""
    fake_claude.queue(stream_fixture("stream_multi_tools.jsonl"))
    out = alphaxiv.call_tools([
        ("get_paper_content", {"url": "https://arxiv.org/abs/2501.12948"}),
        ("discover_papers", {"keywords": ["on-policy distillation"], "difficulty": 3, "prioritize": "recency",
                             "question": "recent on-policy distillation papers for LLMs"}),
        ("get_for_you_feed", {"limit": 5}),
    ])
    assert out[0].result_text.startswith("## Research Report")
    assert out[1].result_text.startswith("1. [ID=2612.08461]")
    assert json.loads(out[2].result_text)["papers"][0] == {"universal_paper_id": FOR_YOU[0]}


def test_list_library_large_persisted_result(fake_claude, stream_fixture):
    """A ~110 KB listing: the CLI replaced it with a preview; the raw output is read instead."""
    fake_claude.queue(stream_fixture("stream_persisted_list_library.jsonl"))
    data = alphaxiv.list_library()
    assert len(data["folders"]) == N_FOLDERS + 1
    big = next(f for f in data["folders"] if f["name"] == LARGE_FOLDER_NAME)
    assert len(big["papers"]) == LARGE_FOLDER_SIZE


def test_list_library_bad_json(fake_claude):
    Bridge(fake_claude, list_library="Sorry, I can't do that")
    with pytest.raises(alphaxiv.AlphaxivError, match="not JSON"):
        alphaxiv.list_library()


# ------------------------------------------------------------------------------------------------
# parse_discover
# ------------------------------------------------------------------------------------------------
def test_parse_discover_fixture(fixture_text):
    items = alphaxiv.parse_discover(fixture_text("discover_papers.txt"))
    assert len(items) == 39
    first = items[0]
    assert first == {
        "arxiv_id": "2612.08461",
        "paper_id": "2612.08461",
        "title": "Causally De-duplicated On-Policy Distillation",
        "url": "https://www.alphaxiv.org/abs/2612.08461",
        "published_date": "2026-12-05",
        "orgs": ["Rutgers University", "Meta", "Amazon", "University of Pennsylvania", "University of Oklahoma",
                 "Carnegie Mellon University", "Google"],
        "votes": 0,
        "views": 7,
        "snippet": first["snippet"],
        "authors": [],
        "in_library": False,
        "status": None,
    }
    assert first["snippet"].startswith("Distilling long-form reasoning") and first["snippet"].endswith("...")
    by_id = {i["paper_id"]: i for i in items}
    assert by_id["2611.28359"]["orgs"] == ["University of California, Merced"]
    assert by_id["2604.13016"]["votes"] == 337 and by_id["2604.13016"]["views"] == 11442
    assert by_id["2611.20687"]["title"] == (
        "Rethinking Supervision Scaling in On-Policy Distillation: From Dense Supervision to Stochastic Horizons")
    assert all(i["url"].startswith("https://www.alphaxiv.org/abs/") and "utm" not in i["url"] for i in items)
    # every result validates as a DiscoverResult
    from research_assist.models import DiscoverResult
    for i in items:
        DiscoverResult(**i)


def test_parse_discover_variants():
    text = "\n".join([
        "Here are the results:",
        "1. [ID=2501.12948] **DeepSeek-R1: Incentivizing Reasoning (in LLMs) via RL — ünïcode** "
        "(https://www.alphaxiv.org/abs/2501.12948?utm_source=alphaxiv-mcp). Published 2025-01-22 · 1,204 votes · 2.5k views: "
        "We introduce DeepSeek-R1...",
        "2. [ID=2402.00001] **No orgs or stats** (https://www.alphaxiv.org/abs/2402.00001). Published 2024-02-01: Short...",
        "3. [ID=2403.00002] **Org: with colon** (https://www.alphaxiv.org/abs/2403.00002). Published 2024-03-01 by Lab: West, "
        "MIT · 3 votes · 9 views: snippet: with colon...",
        "4. [ID=2404.00003] **Orgs no stats** (https://www.alphaxiv.org/abs/2404.00003). Published 2024-04-01 by A Lab, B Uni: text...",
        "5. [ID=2606.sample-tech-report] **Hosted report** (https://www.alphaxiv.org/abs/2606.sample-tech-report). Published 2026-06-04 "
        "by Example Lab · 4 votes · 50 views: report...",
        "6. [ID=2501.12948] **Duplicate** (https://www.alphaxiv.org/abs/2501.12948). Published 2025-01-22: dup...",
        "7. this line is malformed",
        "8. [ID=2405.00004] **No url**. Published 2024-05-01 by X · 1 vote · 1 view: y...",
        "",
        "Showing 8 results.",
    ])
    items = alphaxiv.parse_discover(text)
    assert [i["paper_id"] for i in items] == ["2501.12948", "2402.00001", "2403.00002", "2404.00003",
                                               "ax:2606.sample-tech-report", "2405.00004"]
    a, b, c, d, e, f = items
    assert a["title"] == "DeepSeek-R1: Incentivizing Reasoning (in LLMs) via RL — ünïcode"
    assert a["orgs"] == [] and a["votes"] == 1204 and a["views"] == 2500 and a["published_date"] == "2025-01-22"
    assert b["orgs"] == [] and b["votes"] is None and b["views"] is None and b["snippet"] == "Short..."
    assert c["orgs"] == ["Lab: West", "MIT"] and c["votes"] == 3 and c["snippet"] == "snippet: with colon..."
    assert d["orgs"] == ["A Lab", "B Uni"] and d["snippet"] == "text..."
    assert e["arxiv_id"] is None and e["url"] == "https://www.alphaxiv.org/abs/2606.sample-tech-report"
    assert f["url"] == "https://www.alphaxiv.org/abs/2405.00004" and f["votes"] == 1 and f["views"] == 1
    assert f["snippet"] == "y..."  # the footer after the blank line is not part of the snippet
    assert alphaxiv.parse_discover("") == [] and alphaxiv.parse_discover("No papers found.") == []


def test_salient_keywords():
    assert alphaxiv.salient_keywords("recent on-policy distillation papers for LLMs") == ["on-policy distillation", "LLMs"]
    assert alphaxiv.salient_keywords("Compare GRPO and DAPO?") == ["Compare GRPO", "DAPO"]
    assert alphaxiv.salient_keywords("the of and") == ["the of and"]


# ------------------------------------------------------------------------------------------------
# discover / feeds
# ------------------------------------------------------------------------------------------------
def test_discover_caches_and_marks_library(fake_claude, fixture_text):
    bridge = Bridge(fake_claude, discover_papers=fixture_text("discover_papers.txt"))
    add_paper("2611.30325", status="reading")
    add_paper("2612.10449", status="inbox")
    n_papers = db.conn().execute("SELECT count(*) FROM papers").fetchone()[0]

    res, cached = alphaxiv.discover_cached("recent on-policy distillation papers for LLMs")
    assert not cached and len(res) == 39
    assert bridge.calls_of("discover_papers") == [("discover_papers", {
        "keywords": ["on-policy distillation", "LLMs"], "question": "recent on-policy distillation papers for LLMs",
        "difficulty": 4})]
    by_id = {r.paper_id: r for r in res}
    assert by_id["2611.30325"].in_library and by_id["2611.30325"].status == "reading"
    assert not by_id["2612.10449"].in_library and by_id["2612.10449"].status == "inbox"
    assert not by_id["2612.08461"].in_library and by_id["2612.08461"].status is None
    assert db.conn().execute("SELECT count(*) FROM papers").fetchone()[0] == n_papers  # no rows created

    # same request (normalised) → cache; library state is re-read
    papers.set_status("2612.10449", "to_read")
    res2, cached2 = alphaxiv.discover_cached("  Recent on-policy  distillation papers for LLMs ")
    assert cached2 and len(bridge.sessions) == 1
    assert {r.paper_id: r for r in res2}["2612.10449"].in_library

    # different options → new call; explicit keywords and prioritize are passed through
    alphaxiv.discover("on-policy distillation", ["OPD"], prioritize="recency", difficulty=6)
    assert bridge.calls_of("discover_papers")[-1][1] == {
        "keywords": ["OPD"], "question": "on-policy distillation", "difficulty": 6, "prioritize": "recency"}

    # expiry after 6 h
    db.conn().execute("UPDATE discover_cache SET created_at = ?",
                      ((datetime.now(UTC) - timedelta(hours=7)).strftime("%Y-%m-%dT%H:%M:%SZ"),))
    _, cached3 = alphaxiv.discover_cached("recent on-policy distillation papers for LLMs")
    assert not cached3 and len(bridge.sessions) == 3


def meta(aid: str, title: str = "T") -> arxiv.ArxivMeta:
    return arxiv.ArxivMeta(arxiv_id=aid, title=f"{title} {aid}", authors=["Ada Lovelace"], abstract=f"Abstract {aid}",
                           published_date="2026-11-01", updated_date="2026-11-02", categories=["cs.LG"])


def test_feed_filters_enriches_and_caches(fake_claude, monkeypatch):
    a, b, c = FOR_YOU[:3]
    payload = {"papers": [{"universal_paper_id": a}, {"universal_paper_id": "blog-post-on-agents"},
                          {"universal_paper_id": b + "v2"}, {"universal_paper_id": a},
                          {"universal_paper_id": c}, {"universal_paper_id": "2612.99999"}]}
    bridge = Bridge(fake_claude, get_for_you_feed=json.dumps(payload))
    fetched: list[list[str]] = []

    def fake_fetch(ids):
        fetched.append(list(ids))
        return {i: meta(i) for i in ids if i != "2612.99999"}

    monkeypatch.setattr(arxiv, "fetch_metadata", fake_fetch)
    add_paper(c, status="done")
    assert alphaxiv.feed_ids("for_you", 3) == [a, b, c]
    res, cached = alphaxiv.feed_cached("for_you", 30)
    assert not cached
    assert fetched[-1] == [a, b, c, "2612.99999"]
    assert [r.paper_id for r in res] == [a, b, c]   # unknown to arXiv: dropped
    r0 = res[0]
    assert r0.snippet == f"Abstract {a}" and r0.authors == ["Ada Lovelace"]
    assert r0.url == f"https://www.alphaxiv.org/abs/{a}" and r0.published_date == "2026-11-01"
    assert res[2].in_library and res[2].status == "done"
    assert bridge.calls_of("get_for_you_feed")[-1] == ("get_for_you_feed", {"limit": alphaxiv.FEED_FETCH_LIMIT})
    _, cached2 = alphaxiv.feed_cached("for_you", 30)
    assert cached2 and len(bridge.sessions) == 2
    with pytest.raises(ValueError):
        alphaxiv.feed_ids("cold", 3)  # type: ignore[arg-type]


def test_feed_fetched_once_per_kind_and_sliced(fake_claude, monkeypatch):
    ids = [f"2612.{i:05d}" for i in range(1, 61)]
    bridge = Bridge(fake_claude, get_hot_feed=json.dumps({"papers": [{"universal_paper_id": i} for i in ids]}),
                    get_for_you_feed=json.dumps({"papers": [{"universal_paper_id": ids[0]}]}))
    fetched: list[list[str]] = []
    monkeypatch.setattr(arxiv, "fetch_metadata", lambda xs: fetched.append(list(xs)) or {i: meta(i) for i in xs})
    res, cached = alphaxiv.feed_cached("hot", 5)
    assert not cached and [r.paper_id for r in res] == ids[:5]
    assert bridge.calls_of() == [("get_hot_feed", {"limit": alphaxiv.FEED_FETCH_LIMIT})] and fetched == [ids]
    for limit in (1, 2, 30, 59, 200):     # every other limit is served from the one cached fetch
        res, cached = alphaxiv.feed_cached("hot", limit)
        assert cached and [r.paper_id for r in res] == ids[:limit]
    assert len(bridge.sessions) == 1 and len(fetched) == 1
    alphaxiv.feed_cached("for_you", 30)   # the other kind is its own fetch
    assert len(bridge.sessions) == 2
    with pytest.raises(ValueError):
        alphaxiv.feed_cached("cold", 3)  # type: ignore[arg-type]


def _gated(fake_claude, result: str | Exception):
    """A fake claude whose sessions block until gate is set; returns (gate, started, sessions)."""
    gate, started = threading.Event(), threading.Event()
    sessions: list[str] = []

    def handler(prompt, **kw):
        sessions.append(prompt)
        started.set()
        assert gate.wait(10)
        if isinstance(result, Exception):
            raise result
        (name, args), = [(n, a) for n, a in requested_calls(prompt)]
        return run_with(tc(name, args, result))

    fake_claude.handler = handler
    return gate, started, sessions


def _in_threads(n: int, fn) -> tuple[list[threading.Thread], list]:
    out: list = []

    def target():
        try:
            out.append(fn())
        except Exception as e:  # noqa: BLE001 - collected for the assertions
            out.append(e)
        finally:
            db.close_thread_connection()

    threads = [threading.Thread(target=target) for _ in range(n)]
    for t in threads:
        t.start()
    return threads, out


def test_feed_concurrent_misses_share_one_fetch(fake_claude, monkeypatch):
    monkeypatch.setattr(arxiv, "fetch_metadata", lambda xs: {i: meta(i) for i in xs})
    gate, started, sessions = _gated(fake_claude, json.dumps({"papers": [{"universal_paper_id": "2612.00001"}]}))
    threads, out = _in_threads(6, lambda: alphaxiv.feed_cached("hot", 10))
    assert started.wait(5)
    time.sleep(0.3)                       # the others reach the in-flight fetch and wait on it
    gate.set()
    for t in threads:
        t.join(10)
    assert len(sessions) == 1 and len(out) == 6
    assert all([r.paper_id for r in res] == ["2612.00001"] for res, _ in out)


# ------------------------------------------------------------------------------------------------
# overview
# ------------------------------------------------------------------------------------------------
def test_overview_fetch_cache_refresh(fake_claude, fixture_text):
    report = fixture_text("get_paper_content.md")
    bridge = Bridge(fake_claude, get_paper_content=report)
    pid = add_paper("2501.12948")
    ov = alphaxiv.get_overview(pid)
    assert ov.markdown == report.strip() and ov.paper_id == pid
    assert bridge.calls_of("get_paper_content") == [("get_paper_content", {"url": "https://arxiv.org/abs/2501.12948"})]
    row = papers.get_paper(pid)
    assert row["overview"] == report.strip() and row["overview_fetched_at"] == ov.fetched_at
    assert db.conn().execute("SELECT count(*) FROM papers_fts WHERE papers_fts MATCH 'overview:distillation'").fetchone()[0] == 1
    assert alphaxiv.get_overview(pid).markdown == report.strip() and len(bridge.sessions) == 1   # cached
    bridge.on("get_paper_content", "## Research Report: v2\n" + "x" * 500)
    assert alphaxiv.get_overview(pid, refresh=True).markdown.startswith("## Research Report: v2")
    assert len(bridge.sessions) == 2


def test_overview_private_paper_url_and_cap(fake_claude):
    bridge = Bridge(fake_claude, get_paper_content="line\n" * 30_000)
    pid, _ = papers.upsert_paper({"alphaxiv_id": PRIVATE_B, "title": "Private"}, origin="alphaxiv_sync")
    assert pid == "ax:" + PRIVATE_B
    ov = alphaxiv.get_overview(pid)
    assert bridge.calls_of()[0][1] == {"url": "https://www.alphaxiv.org/abs/" + PRIVATE_B}
    assert len(ov.markdown) <= alphaxiv.OVERVIEW_MAX_CHARS + 40 and ov.markdown.endswith("*[report truncated]*")


@pytest.mark.parametrize("result,is_error", [("", False), ("Paper not found.", False),
                                             ("Error: could not fetch paper", True)])
def test_overview_no_content(fake_claude, result, is_error):
    Bridge(fake_claude, get_paper_content=lambda a: (result, is_error))
    pid = add_paper("2501.00001")
    with pytest.raises(LookupError, match="no report"):
        alphaxiv.get_overview(pid)
    assert papers.get_paper(pid)["overview"] is None


def test_overview_from_persisted_stream(fake_claude, stream_fixture):
    """A new paper without a report: alphaXiv returns the full text (~80 KB), which the CLI persisted."""
    pid = add_paper("2612.10994")
    fake_claude.queue(stream_fixture("stream_persisted_paper_content.jsonl"))
    ov = alphaxiv.get_overview(pid)
    assert ov.markdown.startswith("Synthetic Paper:") and not claude_cli.is_persisted_preview(ov.markdown)
    assert papers.get_paper(pid)["overview"] == ov.markdown


def test_overview_never_caches_a_persisted_preview(fake_claude, monkeypatch):
    pid = add_paper("2612.02061")
    Bridge(fake_claude, get_paper_content=PREVIEW)      # the bridge rejects it ...
    with pytest.raises(alphaxiv.AlphaxivError, match="too large"):
        alphaxiv.get_overview(pid)
    monkeypatch.setattr(alphaxiv, "call_tool", lambda *a, **kw: "  " + PREVIEW)   # ... and so does get_overview
    with pytest.raises(alphaxiv.AlphaxivError, match="preview"):
        alphaxiv.get_overview(pid, refresh=True)
    assert papers.get_paper(pid)["overview"] is None


def test_overview_concurrent_refreshes_share_one_call(fake_claude):
    pid = add_paper("2501.12948")
    report = "## Research Report: shared\n" + "x" * 400
    gate, started, sessions = _gated(fake_claude, report)
    threads, out = _in_threads(5, lambda: alphaxiv.get_overview(pid, refresh=True))
    assert started.wait(5)
    time.sleep(0.3)
    gate.set()
    for t in threads:
        t.join(10)
    assert len(sessions) == 1 and len(out) == 5
    assert all(o.markdown == report for o in out)
    # A later refresh (nothing in flight) fetches again.
    alphaxiv.get_overview(pid, refresh=True)
    assert len(sessions) == 2


def test_overview_concurrent_failure_is_shared(fake_claude):
    pid = add_paper("2501.12948")
    gate, started, sessions = _gated(fake_claude, claude_cli.ClaudeBusy("claude is busy"))
    threads, out = _in_threads(4, lambda: alphaxiv.get_overview(pid))
    assert started.wait(5)
    time.sleep(0.3)
    gate.set()
    for t in threads:
        t.join(10)
    assert len(sessions) == 1 and len(out) == 4
    assert all(isinstance(e, alphaxiv.AlphaxivBusy) for e in out)
    assert not alphaxiv._flights


def test_overview_unknown_paper():
    with pytest.raises(LookupError):
        alphaxiv.get_overview("2501.99999")


# ------------------------------------------------------------------------------------------------
# ask
# ------------------------------------------------------------------------------------------------
def qa_run(answer: str | None = "The paper says X (p. 3).", reads: bool = True, **kw) -> ClaudeRun:
    calls = [tc("answer_pdf_queries", {"paper": "2501.12948", "queries": ["q"]},
                '<paper id="2501.12948"><page num="3">X</page></paper>')] if reads else []
    return ClaudeRun(ok=True, structured={"answer_md": answer} if answer is not None else None, tool_calls=calls,
                     mcp_status={"claude.ai Alphaxiv": "connected"}, cost_usd=0.02, duration_ms=12000, **kw)


def test_ask_runs_job_and_stores_answer(fake_claude):
    pid = add_paper("2501.12948", abstract="We study RL for reasoning.")
    fake_claude.queue(qa_run())
    qa = alphaxiv.ask_paper(pid, "  What reward do they use?  ")
    assert qa.question == "What reward do they use?"
    row = alphaxiv.get_qa(qa.id)
    assert row["status"] == "ready" and row["answer_md"] == "The paper says X (p. 3)." and row["model"] == "sonnet"
    kw = fake_claude.calls[0]
    assert kw["model"] == "sonnet" and kw["max_turns"] == 12 and kw["timeout_s"] == 300
    assert kw["slot_wait_s"] == alphaxiv.QA_SLOT_WAIT_S < kw["timeout_s"]
    assert kw["allowed_tools"] == [ALPHAXIV_PREFIX + "answer_pdf_queries", ALPHAXIV_PREFIX + "get_paper_content"]
    assert kw["json_schema"]["required"] == ["answer_md"]
    assert 'paper="2501.12948"' in kw["prompt"] and "What reward do they use?" in kw["prompt"]
    assert "https://arxiv.org/abs/2501.12948" in kw["prompt"] and "We study RL for reasoning." in kw["prompt"]
    job = jobs.get_job(row["job_id"])
    assert job["kind"] == "paper_ask" and job["status"] == "succeeded"
    assert job["result"]["answer_md"] == "The paper says X (p. 3)." and job["result"]["job_id"] == job["id"]
    detail = papers.get_detail(pid)
    assert detail.qa[0].status == "ready"


def test_ask_returns_running_row(monkeypatch):
    pid = add_paper("2501.12948")
    submitted = []
    monkeypatch.setattr(jobs, "submit", lambda kind, args, **kw: submitted.append((kind, args)) or 77)
    qa = alphaxiv.ask_paper(pid, "Why?")
    assert qa.status == "running" and submitted == [("paper_ask", {"qa_id": qa.id})]
    assert alphaxiv.get_qa(qa.id)["job_id"] == 77


@pytest.mark.parametrize("run,expect", [
    (qa_run(reads=False, error=None), "could not read the paper"),
    (qa_run(answer=None), "no answer"),
    (ClaudeRun(ok=False, mcp_status={"claude.ai Alphaxiv": "needs-auth"}), "connector unavailable"),
    (claude_cli.ClaudeError("claude timed out after 300s"), "timed out"),
    (claude_cli.ClaudeBusy("claude is busy: 2 runs are already in progress"), "claude is busy"),
])
def test_ask_failures_mark_row_failed(fake_claude, run, expect):
    pid = add_paper("2501.12948")
    fake_claude.queue(run)
    qa = alphaxiv.ask_paper(pid, "What is it?")
    row = alphaxiv.get_qa(qa.id)
    assert row["status"] == "failed" and expect in row["error"]
    assert jobs.get_job(row["job_id"])["status"] == "failed"


def test_ask_private_paper_uses_alphaxiv_url(fake_claude):
    pid, _ = papers.upsert_paper({"alphaxiv_id": PRIVATE_C, "title": "Notes"}, origin="alphaxiv_sync")
    fake_claude.queue(qa_run())
    alphaxiv.ask_paper(pid, "What is it?")
    assert f'paper="https://www.alphaxiv.org/abs/{PRIVATE_C}"' in fake_claude.calls[0]["prompt"]


def test_fail_stale_questions():
    pid = add_paper("2501.12948")
    old = (datetime.now(UTC) - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    c = db.conn()
    c.execute("INSERT INTO paper_qa(paper_id, question, status, created_at) VALUES (?, 'q', 'running', ?)", (pid, old))
    c.execute("INSERT INTO jobs(kind, status, args, created_at) VALUES ('paper_ask', 'running', '{}', ?)", (old,))
    live_job = c.execute("SELECT max(id) FROM jobs").fetchone()[0]
    c.execute("INSERT INTO paper_qa(paper_id, question, status, job_id, created_at) VALUES (?, 'q2', 'running', ?, ?)",
              (pid, live_job, old))
    c.execute("INSERT INTO paper_qa(paper_id, question, status, created_at) VALUES (?, 'q3', 'running', ?)",
              (pid, db.now_iso()))
    assert alphaxiv.fail_stale_questions() == 1
    statuses = [r["status"] for r in c.execute("SELECT status FROM paper_qa ORDER BY id")]
    assert statuses == ["failed", "running", "running"]
