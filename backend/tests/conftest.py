"""Shared test fixtures.

Every test gets a fresh data dir + database (RA_DATA_DIR=tmp), auth disabled, scheduler off, no sample
library and jobs running inline. Nothing here touches the network or the real claude CLI:

  * `fake_claude` replaces claude_cli.run_claude. Queue responses with fake_claude.queue(run) or give it
    a handler fake_claude.handler = lambda prompt, **kw: ClaudeRun(...). Calls are recorded in
    fake_claude.calls as dicts {prompt, **kwargs}.
  * `stream_fixture(name)` parses a recorded claude stream from tests/fixtures: stream_list_library.jsonl,
    stream_multi_tools.jsonl, ... (real `claude -p` output with ids normalised; the alphaXiv library in
    them is the made-up one from synthetic_library.py, which also writes these files).
  * `fixture_text(name)` returns a fixture file's text: list_library.json, discover_papers.txt,
    get_for_you_feed.json, get_paper_content.md, arxiv_query.xml.
  * The claude, gh and tailscale CLIs are a fake that exits 1 (fake_cli.py), never the ones installed here.

Tests that need the real world are marked @pytest.mark.live and are skipped unless run with -m live.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fake_cli import write_fake_cli

FIXTURES = Path(__file__).parent / "fixtures"


def pytest_collection_modifyitems(config, items):
    if "live" in (config.getoption("-m") or ""):
        return
    skip = pytest.mark.skip(reason="live test: run with -m live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def failing_cli(tmp_path_factory) -> str:
    """A command that exits 1 whatever it is asked (like /bin/false, on every OS)."""
    return str(write_fake_cli(tmp_path_factory.mktemp("bin"), "false", "sys.exit(1)"))


@pytest.fixture(autouse=True)
def app_env(tmp_path, monkeypatch, failing_cli):
    monkeypatch.setenv("RA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RA_DEV_NO_AUTH", "1")
    monkeypatch.setenv("RA_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("RA_FRONTEND_DIST", str(tmp_path / "no-frontend"))
    monkeypatch.delenv("RA_GITHUB_CLIENT_ID", raising=False)
    # Never reach the real claude/gh/tailscale from tests: a leaked call would act on the developer's own
    # alphaXiv library, GitHub account or tailnet. A CLI that exits 1 makes any unmocked call fail fast.
    monkeypatch.setenv("RA_CLAUDE_BIN", failing_cli)
    monkeypatch.setenv("RA_GH_BIN", failing_cli)
    monkeypatch.setenv("RA_TAILSCALE_BIN", failing_cli)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))   # never the real ~/.claude
    monkeypatch.delenv("RA_ALLOW_CLAUDE_IN_TESTS", raising=False)
    from research_assist import config, db, jobs

    # The deployed .env (RA_PUBLIC_URL, RA_TIMEZONE, ...) must not leak into tests, nor the machine's zone.
    monkeypatch.setattr(config, "_load_dotenv", lambda: None)
    for name in ("RA_HOST", "RA_PORT", "RA_TIMEZONE", "RA_PUBLIC_URL", "TZ", "RA_AUTH", "RA_TOKEN",
                 "RA_IN_CONTAINER", "RA_MODELS_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RA_DEMO", "0")   # an empty database stays empty (test_demo.py seeds on purpose)
    monkeypatch.setenv("RA_TIMEZONE", "America/New_York")   # the same "today" on every machine, and not UTC
    config.reset_config()
    db.reset_for_tests()
    monkeypatch.setattr(jobs, "INLINE", True)
    db.init_db()
    yield tmp_path
    db.reset_for_tests()
    config.reset_config()


@pytest.fixture(autouse=True)
def no_pdf_downloads(request, monkeypatch):
    """Syncs and paper additions chain the fulltext job, and jobs run inline in tests: never let one fetch
    a real PDF from arxiv.org or Zotero. test_fulltext.py exercises the downloads against respx instead."""
    if request.module.__name__.endswith("test_fulltext"):
        return
    from research_assist import fulltext

    def refuse(*_a, **_k):
        raise fulltext.FetchError("PDF downloads are disabled in tests")

    monkeypatch.setattr(fulltext, "_download_arxiv", refuse)
    monkeypatch.setattr(fulltext, "_download_zotero", refuse)


@pytest.fixture
def client(app_env):
    from fastapi.testclient import TestClient

    from research_assist.app import create_app

    with TestClient(create_app()) as c:
        yield c


class FakeClaude:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._queue: list[Any] = []
        self.handler: Callable[..., Any] | None = None

    def queue(self, run: Any) -> None:
        """Queue a ClaudeRun (or an Exception to raise) for the next call."""
        self._queue.append(run)

    def __call__(self, prompt: str, **kwargs: Any):
        self.calls.append({"prompt": prompt, **kwargs})
        if self._queue:
            item = self._queue.pop(0)
        elif self.handler is not None:
            item = self.handler(prompt, **kwargs)
        else:
            raise AssertionError(f"unexpected claude call: {prompt[:200]!r}")
        if isinstance(item, BaseException):
            raise item
        return item


@pytest.fixture
def fake_claude(monkeypatch) -> FakeClaude:
    from research_assist import claude_cli

    fake = FakeClaude()
    monkeypatch.setattr(claude_cli, "run_claude", fake)
    return fake


@pytest.fixture
def stream_fixture():
    from research_assist.claude_cli import parse_stream

    def load(name: str):
        return parse_stream((FIXTURES / name).read_text(encoding="utf-8").splitlines())

    return load


@pytest.fixture
def fixture_text():
    def load(name: str) -> str:
        return (FIXTURES / name).read_text(encoding="utf-8")

    return load
