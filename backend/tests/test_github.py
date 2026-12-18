"""github.py: connection modes, device flow, refresh job (ranking, privacy, starred, errors), endpoints.

All GitHub traffic is mocked with respx; the gh CLI is replaced via github._run_gh.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx

from research_assist import claude_cli, config, db, github, jobs
from research_assist.claude_cli import ClaudeRun

API = "https://api.github.com"
LOGIN = "octo"


def ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------------------------------------
# gh CLI fake
# ------------------------------------------------------------------------------------------------
class FakeGh:
    def __init__(self) -> None:
        self.login: str | None = None
        self.tokens: list[str] = []
        self.calls: list[list[str]] = []
        self.json_supported = True

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        if args[:2] == ["auth", "token"]:
            if not self.tokens:
                return subprocess.CompletedProcess(args, 1, "", "no oauth token found for github.com")
            tok = self.tokens[0] if len(self.tokens) == 1 else self.tokens.pop(0)
            return subprocess.CompletedProcess(args, 0, tok + "\n", "")
        if args[:2] == ["auth", "status"]:
            if "--json" in args:
                if not self.json_supported:
                    return subprocess.CompletedProcess(args, 1, "", "unknown flag: --json")
                accts = [{"state": "success", "active": True, "host": "github.com", "login": self.login}] if self.login else []
                return subprocess.CompletedProcess(args, 0, json.dumps({"hosts": {"github.com": accts}}), "")
            if self.login:
                return subprocess.CompletedProcess(args, 0, "", f"github.com\n  ✓ Logged in to github.com as {self.login} (oauth_token)\n")
            return subprocess.CompletedProcess(args, 1, "", "You are not logged into any GitHub hosts.")
        raise AssertionError(f"unexpected gh call {args}")


@pytest.fixture(autouse=True)
def gh(monkeypatch) -> FakeGh:
    fake = FakeGh()
    monkeypatch.setattr(github, "_run_gh", fake)
    github._cache.clear()
    yield fake
    github._cache.clear()


@pytest.fixture
def no_refresh(monkeypatch) -> list[str]:
    submitted: list[str] = []
    monkeypatch.setattr(github, "submit_refresh", lambda trigger="manual": submitted.append(trigger) or 0)
    return submitted


def connect_pat(token: str = "ghp_test") -> None:
    github._activate("pat", LOGIN, token)


# ------------------------------------------------------------------------------------------------
# GitHub API fake
# ------------------------------------------------------------------------------------------------
def repo(full: str, *, private: bool = False, pushed: str | None = None, **kw: Any) -> dict[str, Any]:
    return {"full_name": full, "private": private, "pushed_at": pushed or ago(1), "html_url": f"https://github.com/{full}",
            "description": kw.get("description", f"{full} description"), "language": kw.get("language", "Python"),
            "topics": kw.get("topics", []), "default_branch": "main"}


def commit(sha: str, message: str, days: float, *, login: str | None = None, name: str = "Someone",
           bot: bool = False) -> dict[str, Any]:
    author = {"login": login, "type": "Bot" if bot else "User"} if login else None
    return {"sha": sha, "author": author, "commit": {"message": message, "author": {"name": name, "date": ago(days)}}}


def event(etype: str, full: str, days: float, payload: dict[str, Any], *, public: bool = True, actor: str = LOGIN) -> dict:
    return {"type": etype, "actor": {"login": actor}, "repo": {"name": full}, "public": public,
            "created_at": ago(days), "payload": payload}


class FakeGithub:
    def __init__(self) -> None:
        self.valid_tokens = {"ghp_test", "gho_test", "gho_cli"}
        self.repos = [
            repo("octo/rl-trainer", private=True, pushed=ago(1), description="GRPO trainer for LLM reasoning",
                 topics=["reinforcement-learning", "llm"]),
            repo("octo/dotfiles", pushed=ago(20), language="Shell"),
            repo("bigorg/infra", pushed=ago(2)),              # pushed by others only
            repo("octo/new-idea", pushed=ago(5)),
            repo("octo/ancient", pushed=ago(100)),
        ]
        self.events_pages: list[list[dict]] = [[
            event("PushEvent", "octo/rl-trainer", 1, {"ref": "refs/heads/main", "head": "abc"}, public=False),
            event("PushEvent", "octo/rl-trainer", 2, {"ref": "refs/heads/main", "head": "abd"}, public=False),
            event("PullRequestEvent", "octo/rl-trainer", 1,
                  {"action": "opened", "number": 7, "pull_request": {"number": 7}}, public=False),
            event("PushEvent", "someone/agent-bench", 3, {"ref": "refs/heads/fix-tools"}),
            event("CreateEvent", "octo/new-idea", 5, {"ref_type": "repository", "ref": None}),
            event("WatchEvent", "deepseek-ai/DeepSeek-R1", 3, {"action": "started"}),
            event("PushEvent", "octo/rl-trainer", 1, {"ref": "refs/heads/main"}, actor="someone-else"),
            event("PushEvent", "octo/ancient", 40, {"ref": "refs/heads/main"}),
        ]]
        self.search_items = [
            {"repository_url": f"{API}/repos/octo/rl-trainer", "number": 7, "title": "Add KL-regularised GRPO loss",
             "pull_request": {"merged_at": None}, "state": "open", "updated_at": ago(1)},
            {"repository_url": f"{API}/repos/someone/agent-bench", "number": 12, "title": "Fix tool-call parsing",
             "pull_request": {"merged_at": ago(3)}, "state": "closed", "updated_at": ago(3)},
        ]
        self.commits = {   # (repo, branch or None for the default branch) -> commits
            ("octo/rl-trainer", None): [
                commit("a1", "Implement group-relative advantages\n\nlong body", 1, login=LOGIN),
                commit("a2", "Fix reward normalisation", 2, name="Octo Cat"),          # unlinked email, own repo
                commit("a3", "Refactor rollout workers", 2, login="other-dev"),         # a collaborator
                commit("a4", "Bump torch", 3, login="dependabot[bot]", bot=True),
            ],
            ("someone/agent-bench", "fix-tools"): [
                commit("b1", "Use strict JSON for tool calls", 3, name="octo cat"),    # unlinked, name matches
                commit("b2", "Upstream change", 3, name="Random Person"),              # unlinked, someone else
            ],
        }
        self.commit_requests: list[tuple[str, str | None]] = []
        self.extra_repos = {"someone/agent-bench": repo("someone/agent-bench", pushed=ago(3), description="Agent benchmark")}
        self.readmes = {"octo/rl-trainer": "<p align=\"center\">\n<img src=\"logo.png\">\n</p>\n"
                                           "[![CI](https://x/badge.svg)](https://x)\n# RL Trainer\n\nGRPO for math reasoning."}
        self.starred = [
            {"starred_at": ago(3), "repo": repo("deepseek-ai/DeepSeek-R1", description="R1 reasoning model")},
            {"starred_at": ago(2), "repo": repo("someone/agent-bench")},
            {"starred_at": ago(60), "repo": repo("old/starred")},
        ]
        self.user_status = 200
        self.repos_response: httpx.Response | None = None

    def _auth(self, request: httpx.Request) -> httpx.Response | None:
        tok = request.headers.get("authorization", "").removeprefix("Bearer ")
        assert request.headers["x-github-api-version"] == "2022-11-28"
        if tok not in self.valid_tokens:
            return httpx.Response(401, json={"message": "Bad credentials"})
        return None

    def handle(self, request: httpx.Request) -> httpx.Response:
        if (denied := self._auth(request)) is not None:
            return denied
        path, params = request.url.path, request.url.params
        if path == "/user":
            return httpx.Response(self.user_status, json={"login": LOGIN, "name": "Octo Cat"})
        if path == "/user/repos":
            assert params["sort"] == "pushed" and "organization_member" in params["affiliation"]
            return self.repos_response or httpx.Response(200, json=self.repos)
        if path == f"/users/{LOGIN}/events":
            page = int(params.get("page", "1"))
            return httpx.Response(200, json=self.events_pages[page - 1] if page <= len(self.events_pages) else [])
        if path == "/search/issues":
            assert params["q"].startswith(f"author:{LOGIN} updated:>=")
            return httpx.Response(200, json={"total_count": len(self.search_items), "items": self.search_items})
        if path == "/user/starred":
            assert request.headers["accept"] == "application/vnd.github.star+json"
            return httpx.Response(200, json=self.starred)
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)(/commits|/readme)?", path)
        if m:
            full, sub = m.group(1), m.group(2)
            if sub == "/commits":
                assert params["since"] and "author" not in params
                self.commit_requests.append((full, params.get("sha")))
                return httpx.Response(200, json=self.commits.get((full, params.get("sha")), []))
            if sub == "/readme":
                assert request.headers["accept"] == "application/vnd.github.raw"
                if full in self.readmes:
                    return httpx.Response(200, text=self.readmes[full])
                return httpx.Response(404, json={"message": "Not Found"})
            if full in self.extra_repos:
                return httpx.Response(200, json=self.extra_repos[full])
            return httpx.Response(404, json={"message": "Not Found"})
        raise AssertionError(f"unexpected GitHub request {request.method} {request.url}")


@pytest.fixture
def gh_api():
    fake = FakeGithub()
    with respx.mock(assert_all_called=False) as m:
        m.route(host="api.github.com").mock(side_effect=fake.handle)
        fake.router = m  # type: ignore[attr-defined]
        yield fake


def summary_handler(prompt: str, **kw: Any) -> ClaudeRun:
    assert kw["json_schema"] == github.SUMMARY_SCHEMA and not kw.get("allowed_tools")
    names = re.findall(r"^### (\S+)", prompt, flags=re.M)
    return ClaudeRun(ok=True, cost_usd=0.02, structured={
        "projects": [{"full_name": n, "summary": f"{n} is a thing. You are hacking on it.",
                      "keywords": ["GRPO", "grpo", " policy optimisation ", "reward models"]} for n in names],
        "focus_summary": "You're building a GRPO trainer for LLM reasoning.",
    })


def rows() -> dict[str, dict[str, Any]]:
    return {r["full_name"]: r for r in github._all_projects()}


# ------------------------------------------------------------------------------------------------
# Connection state
# ------------------------------------------------------------------------------------------------
def test_status_probes_never_raise(monkeypatch):
    assert github.is_connected() is False and github.connected_login() is None
    db.set_kv(github.STATE_KEY, "garbage")
    assert github.is_connected() is False and github.connected_login() is None
    db.set_kv(github.STATE_KEY, {"mode": "pat", "login": LOGIN})   # secret missing
    assert github.is_connected() is False

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(github, "_state", boom)
    assert github.is_connected() is False and github.connected_login() is None and github.focus_summary() is None


def test_gh_cli_login_json_text_and_missing(gh, monkeypatch):
    assert github.gh_cli_login() is None
    gh.login = "octo"
    assert github.gh_cli_login() is None            # negative result cached
    assert github.gh_cli_login(refresh=True) == "octo"
    n = len(gh.calls)
    assert github.gh_cli_login() == "octo" and len(gh.calls) == n   # cached
    gh.json_supported = False
    assert github.gh_cli_login(refresh=True) == "octo"               # old gh: text fallback
    cfg = config.get_config()
    monkeypatch.setattr(github, "get_config", lambda: replace(cfg, gh_bin=None))
    assert github.gh_cli_login(refresh=True) is None
    assert github.get_status().available_modes == {"gh_cli": False, "pat": True, "oauth": False}


def test_pat_connect_validates_and_never_leaks(client, gh_api, no_refresh):
    r = client.post("/api/github/connect", json={"mode": "pat", "token": "ghp_wrong"})
    assert r.status_code == 400 and "401" in r.json()["detail"] and "ghp_wrong" not in r.text
    assert config.read_secret("github_token") is None and not github.is_connected()
    assert client.post("/api/github/connect", json={"mode": "pat"}).status_code == 400
    assert client.post("/api/github/connect", json={"mode": "pat", "token": "a b"}).status_code == 400

    r = client.post("/api/github/connect", json={"mode": "pat", "token": " ghp_test "})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["connected"] and body["mode"] == "pat" and body["login"] == LOGIN
    assert "ghp_test" not in r.text and "ghp_test" not in client.get("/api/github").text
    assert config.read_secret("github_token") == "ghp_test"
    assert no_refresh == ["manual"]
    assert github.connected_login() == LOGIN and github.get_token() == "ghp_test"
    st = client.get("/api/status").json()
    assert st["github_connected"] is True and st["github_login"] == LOGIN


def test_gh_cli_connect_uses_cached_cli_token(client, gh, gh_api, no_refresh):
    r = client.post("/api/github/connect", json={"mode": "gh_cli"})
    assert r.status_code == 400 and "gh auth login" in r.json()["detail"]
    gh.login, gh.tokens = LOGIN, ["gho_cli"]
    r = client.post("/api/github/connect", json={"mode": "gh_cli"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mode"] == "gh_cli" and body["gh_cli_login"] == LOGIN and body["available_modes"]["gh_cli"] is True
    assert config.read_secret("github_token") is None          # gh tokens are never stored
    n = len([c for c in gh.calls if c[:2] == ["auth", "token"]])
    assert github.get_token() == "gho_cli" and github.get_token() == "gho_cli"
    assert len([c for c in gh.calls if c[:2] == ["auth", "token"]]) == n   # cached


def test_disconnect_clears_token_state_and_projects(client, gh_api, fake_claude):
    fake_claude.handler = summary_handler
    connect_pat()
    assert jobs.get_job(jobs.submit("github_refresh"))["status"] == "succeeded"
    assert rows() and github.focus_summary()
    r = client.post("/api/github/disconnect")
    assert r.status_code == 200 and r.json()["connected"] is False and r.json()["projects"] == []
    assert config.read_secret("github_token") is None
    assert db.conn().execute("SELECT count(*) FROM github_projects").fetchone()[0] == 0
    assert github.focus_summary() is None and github.active_projects() == []


def test_switching_account_drops_old_projects():
    connect_pat()
    db.conn().execute("INSERT INTO github_projects(full_name, html_url, updated_at) VALUES ('octo/x', 'u', 'now')")
    github._activate("pat", "octo", "ghp_test2")       # same account: kept
    assert rows()
    github._activate("pat", "someone", "ghp_test3")
    assert not rows()


# ------------------------------------------------------------------------------------------------
# Refresh job
# ------------------------------------------------------------------------------------------------
def test_refresh_ranks_summarises_and_stores(gh_api, fake_claude):
    fake_claude.handler = summary_handler
    connect_pat()
    j = jobs.get_job(jobs.submit("github_refresh"))
    assert j["status"] == "succeeded", (j["error"], j["log"])
    res = j["result"]
    assert res["active"] == 4 and res["starred"] == 1 and res["summarised"] == 5 and res["cost_usd"] == 0.02

    active = [p for p in github.active_projects() if not p["is_starred_only"]]
    assert [p["full_name"] for p in active] == ["octo/rl-trainer", "someone/agent-bench", "octo/new-idea", "octo/dotfiles"]
    r = rows()
    assert "bigorg/infra" not in r and "octo/ancient" not in r and "old/starred" not in r

    rl = r["octo/rl-trainer"]
    texts = [a["text"] for a in rl["activity"]]
    assert "opened PR #7: Add KL-regularised GRPO loss" in texts
    assert "Implement group-relative advantages" in texts and "Fix reward normalisation" in texts
    assert not any(t.startswith("pushed to main") for t in texts)      # default-branch pushes → commits
    assert rl["private"] is True and rl["topics"] == ["reinforcement-learning", "llm"]
    assert rl["summary"].startswith("octo/rl-trainer is a thing")
    assert rl["keywords"] == ["GRPO", "policy optimisation", "reward models"]

    assert "Refactor rollout workers" not in texts and "Bump torch" not in texts   # not the user's commits

    ab = r["someone/agent-bench"]
    assert ab["is_starred_only"] is False and ab["description"] == "Agent benchmark"
    assert {a["text"] for a in ab["activity"]} == {"Use strict JSON for tool calls (on fix-tools)",
                                                   "PR #12 (merged): Fix tool-call parsing"}
    assert ("someone/agent-bench", "fix-tools") in gh_api.commit_requests
    assert r["octo/new-idea"]["activity"][0]["text"] == "created the repository"
    assert r["octo/dotfiles"]["activity"] == [] and r["octo/dotfiles"]["last_activity_at"]
    assert r["deepseek-ai/DeepSeek-R1"]["is_starred_only"] is True and r["deepseek-ai/DeepSeek-R1"]["activity"] == []

    readme = db.conn().execute("SELECT readme_excerpt FROM github_projects WHERE full_name='octo/rl-trainer'").fetchone()[0]
    assert readme == "# RL Trainer\n\nGRPO for math reasoning."

    prompt = fake_claude.calls[0]["prompt"]
    assert "GRPO for math reasoning" in prompt and "[STARRED ONLY]" in prompt
    assert fake_claude.calls[0]["model"] == db.get_settings().brief_model
    assert github.focus_summary() == "You're building a GRPO trainer for LLM reasoning."
    st = github.get_status()
    assert st.connected and st.last_refresh_at and len(st.projects) == 5


def test_refresh_private_filter_and_sticky_exclusion(gh_api, fake_claude, client):
    fake_claude.handler = summary_handler
    connect_pat()
    jobs.submit("github_refresh")
    r = client.patch("/api/github/projects/octo/dotfiles", json={"included": False})
    assert r.status_code == 200 and r.json()["included"] is False
    assert client.patch("/api/github/projects/nobody/nothing", json={"included": False}).status_code == 404

    # Next refresh: private repos off, dotfiles no longer active (but excluded → row kept, never sent to claude).
    db.update_settings({"github_include_private": False})
    gh_api.repos = [x for x in gh_api.repos if x["full_name"] != "octo/dotfiles"]
    j = jobs.get_job(jobs.submit("github_refresh"))
    assert j["status"] == "succeeded", j["error"]
    r = rows()
    assert "octo/rl-trainer" not in r                        # private → dropped
    assert r["octo/dotfiles"]["included"] is False           # sticky exclusion kept
    prompt = fake_claude.calls[-1]["prompt"]
    assert "octo/rl-trainer" not in prompt and "octo/dotfiles" not in prompt and "someone/agent-bench" in prompt
    assert "octo/dotfiles" not in {p["full_name"] for p in github.active_projects()}
    assert "octo/dotfiles" in {p["full_name"] for p in github.active_projects(included_only=False)}


def test_refresh_401_marks_disconnected(gh_api, fake_claude):
    connect_pat("ghp_revoked")
    j = jobs.get_job(jobs.submit("github_refresh"))
    assert j["status"] == "failed" and "401" in j["error"] and "Reconnect" in j["error"]
    assert "ghp_revoked" not in (j["error"] + j["log"])
    assert not github.is_connected() and config.read_secret("github_token") is None
    assert fake_claude.calls == []
    again = jobs.get_job(jobs.submit("github_refresh"))
    assert again["status"] == "failed" and "401" in again["error"]


def test_refresh_gh_cli_rereads_rejected_token(gh, gh_api, fake_claude):
    fake_claude.handler = summary_handler
    gh.login, gh.tokens = LOGIN, ["gho_stale", "gho_cli"]
    db.set_kv(github.STATE_KEY, {"mode": "gh_cli", "login": LOGIN})
    assert github.get_token() == "gho_stale"     # cached stale token
    j = jobs.get_job(jobs.submit("github_refresh"))
    assert j["status"] == "succeeded", j["error"]
    assert github.is_connected()


def test_refresh_rate_limited(gh_api, fake_claude):
    connect_pat()
    reset = int((datetime.now(UTC) + timedelta(minutes=20)).timestamp())
    gh_api.repos_response = httpx.Response(
        403, json={"message": "API rate limit exceeded for user"},
        headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)},
    )
    j = jobs.get_job(jobs.submit("github_refresh"))
    assert j["status"] == "failed" and "rate limit" in j["error"] and "resets at" in j["error"]
    assert github.is_connected()                  # rate limiting doesn't disconnect
    assert fake_claude.calls == []


def test_refresh_claude_failure_keeps_data(gh_api, fake_claude):
    connect_pat()
    fake_claude.queue(ClaudeRun(ok=False, error="claude run ended with error_max_turns: "))
    j = jobs.get_job(jobs.submit("github_refresh"))
    assert j["status"] == "failed" and "summarising with the agent failed" in j["error"]
    r = rows()
    assert len(r) == 5 and all(p["summary"] is None for p in r.values())
    assert github.get_status().last_refresh_at is not None
    fake_claude.queue(claude_cli.ClaudeError("claude CLI not found"))
    j = jobs.get_job(jobs.submit("github_refresh"))
    assert j["status"] == "failed" and "claude CLI not found" in j["error"]


def test_refresh_requires_connection():
    j = jobs.get_job(jobs.submit("github_refresh"))
    assert j["status"] == "failed" and "not connected" in j["error"]


def test_events_pagination_stops_at_lookback(gh_api, fake_claude):
    fake_claude.handler = summary_handler
    connect_pat()
    full_page = [event("PushEvent", "octo/new-idea", 1 + i / 100, {"ref": "refs/heads/dev"}) for i in range(100)]
    gh_api.events_pages = [full_page, [event("PushEvent", "octo/new-idea", 4, {"ref": "refs/heads/dev"}),
                                       event("PushEvent", "octo/new-idea", 45, {"ref": "refs/heads/dev"})], full_page]
    calls: list[int] = []
    orig = gh_api.handle

    def spy(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events"):
            calls.append(int(request.url.params["page"]))
        return orig(request)

    gh_api.handle = spy  # type: ignore[method-assign]
    gh_api.router.routes.clear()
    gh_api.router.route(host="api.github.com").mock(side_effect=spy)
    assert jobs.get_job(jobs.submit("github_refresh"))["status"] == "succeeded"
    assert calls == [1, 2]
    ni = rows()["octo/new-idea"]
    assert ni["activity"][0]["text"] == "pushed to dev (101×)"


# ------------------------------------------------------------------------------------------------
# OAuth device flow
# ------------------------------------------------------------------------------------------------
class FakeClock:
    def __init__(self, on_sleep=None) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []
        self.on_sleep = on_sleep

    def now(self) -> float:
        return self.t

    def sleep(self, stop, seconds: float) -> bool:
        self.sleeps.append(seconds)
        self.t += seconds
        if self.on_sleep:
            self.on_sleep(len(self.sleeps))
        return stop.is_set()


@pytest.fixture
def device(monkeypatch, no_refresh):
    monkeypatch.setenv("RA_GITHUB_CLIENT_ID", "Iv1.testclient")
    config.reset_config()
    clock = FakeClock()
    monkeypatch.setattr(github, "_clock", clock.now)
    monkeypatch.setattr(github, "_sleep", clock.sleep)
    monkeypatch.setattr(github, "_spawn", lambda fn: fn())
    with respx.mock(assert_all_called=False) as m:
        m.post(github.DEVICE_CODE_URL).respond(200, json={
            "device_code": "dev-123", "user_code": "ABCD-1234", "verification_uri": "https://github.com/login/device",
            "expires_in": 900, "interval": 5})
        m.get(f"{API}/user").mock(side_effect=lambda req: httpx.Response(200, json={"login": LOGIN})
                                  if req.headers["authorization"] == "Bearer gho_device"
                                  else httpx.Response(401, json={"message": "Bad credentials"}))
        yield {"clock": clock, "router": m, "submitted": no_refresh}


def token_route(device, responses: list[dict | int]):
    return device["router"].post(github.ACCESS_TOKEN_URL).mock(side_effect=[
        httpx.Response(r, text="upstream error") if isinstance(r, int) else httpx.Response(200, json=r)
        for r in responses])


def test_device_flow_polls_with_slow_down(client, device):
    route = token_route(device, [{"error": "authorization_pending"}, 502, {"error": "slow_down", "interval": 10},
                                 {"access_token": "gho_device", "token_type": "bearer", "scope": "repo,read:user"}])
    r = client.post("/api/github/device/start")
    assert r.status_code == 200, r.text
    assert r.json() == {"user_code": "ABCD-1234", "verification_uri": "https://github.com/login/device",
                        "expires_in": 900, "interval": 5}
    assert device["clock"].sleeps == [5, 5, 5, 10]      # a transient 502 is retried
    body = route.calls[0].request.content.decode()
    assert "grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Adevice_code" in body and "device_code=dev-123" in body
    st = client.get("/api/github").json()
    assert st["connected"] and st["mode"] == "oauth" and st["login"] == LOGIN and st["available_modes"]["oauth"]
    assert config.read_secret("github_token") == "gho_device"
    assert device["submitted"] == ["chain"]
    assert db.get_kv("github_device")["outcome"] == "connected"


def test_device_flow_expires(device):
    device["router"].post(github.DEVICE_CODE_URL).respond(200, json={
        "device_code": "d", "user_code": "U", "verification_uri": "https://github.com/login/device",
        "expires_in": 12, "interval": 5})
    token_route(device, [{"error": "authorization_pending"}] * 5)
    github.start_device_flow()
    assert device["clock"].sleeps == [5, 5, 5]
    assert db.get_kv("github_device")["outcome"] == "expired" and not github.is_connected()


def test_device_flow_denied_and_cancelled(device):
    token_route(device, [{"error": "access_denied", "error_description": "The user has denied your application"}])
    github.start_device_flow()
    assert db.get_kv("github_device")["outcome"] == "denied" and not github.is_connected()

    device["clock"].on_sleep = lambda n: github.disconnect() if n == 2 else None
    device["clock"].sleeps.clear()
    token_route(device, [{"error": "authorization_pending"}, {"access_token": "gho_device"}])
    github.start_device_flow()
    assert db.get_kv("github_device")["outcome"] == "cancelled" and not github.is_connected()


def test_device_start_unconfigured_and_refused(client, monkeypatch):
    assert client.post("/api/github/device/start").status_code == 404
    monkeypatch.setenv("RA_GITHUB_CLIENT_ID", "Iv1.x")
    config.reset_config()
    with respx.mock as m:
        m.post(github.DEVICE_CODE_URL).respond(200, json={"error": "device_flow_disabled",
                                                          "error_description": "Device Flow must be explicitly enabled"})
        r = client.post("/api/github/device/start")
    assert r.status_code == 502 and "Device Flow must be explicitly enabled" in r.json()["detail"]


# ------------------------------------------------------------------------------------------------
# Repos linked to research projects
# ------------------------------------------------------------------------------------------------
def _project(name: str, repos: list[str], status: str = "active") -> int:
    from research_assist import projects
    from research_assist.models import ProjectCreate

    return projects.create_project(ProjectCreate(name=name, repos=repos, status=status)).id   # not connected yet → unvalidated


def test_refresh_always_includes_repos_linked_to_projects(gh_api, fake_claude, monkeypatch):
    fake_claude.handler = summary_handler
    monkeypatch.setattr(github, "MAX_ACTIVE", 2)          # linked repos survive the cut
    gh_api.extra_repos["friend/paper-code"] = repo("friend/paper-code", pushed=ago(400), description="Code for our paper")
    gh_api.extra_repos["octo/shelved"] = repo("octo/shelved", pushed=ago(300))
    _project("Agentic RL", ["octo/ancient", "https://github.com/friend/paper-code", "ghost/missing"])
    _project("Old idea", ["octo/shelved"], status="paused")
    connect_pat()

    j = jobs.get_job(jobs.submit("github_refresh"))
    assert j["status"] == "succeeded", (j["error"], j["log"])
    assert "always including 3 repos linked to research projects" in j["log"]
    assert "project repo ghost/missing is unavailable on GitHub" in j["log"]
    active = [p["full_name"] for p in github.active_projects() if not p["is_starred_only"]]
    assert active[:2] == ["octo/rl-trainer", "someone/agent-bench"]          # the ranked top MAX_ACTIVE
    assert set(active[2:]) == {"octo/ancient", "friend/paper-code"}          # no recent activity, still kept
    r = rows()
    assert "octo/shelved" not in r and "ghost/missing" not in r and "octo/new-idea" not in r
    assert r["friend/paper-code"]["description"] == "Code for our paper"

    prompt = fake_claude.calls[0]["prompt"]
    block = prompt.split("### friend/paper-code", 1)[1].split("###", 1)[0]
    assert "Linked to the user's research project(s): Agentic RL" in block
    assert "research project" not in prompt.split("### octo/rl-trainer", 1)[1].split("###", 1)[0]


def test_refresh_skips_private_linked_repo_when_private_is_off(gh_api, fake_claude):
    fake_claude.handler = summary_handler
    _project("Trainer", ["octo/rl-trainer"])
    db.update_settings({"github_include_private": False})
    connect_pat()
    j = jobs.get_job(jobs.submit("github_refresh"))
    assert j["status"] == "succeeded", j["error"]
    assert "project repo octo/rl-trainer is private and private repos are off" in j["log"]
    assert "octo/rl-trainer" not in rows()


def test_refresh_error_is_reported_in_status_until_next_success(gh_api, fake_claude, client):
    fake_claude.handler = summary_handler
    connect_pat()
    assert github.get_status().last_error is None
    gh_api.repos_response = httpx.Response(502, text="bad gateway")
    j = jobs.get_job(jobs.submit("github_refresh"))
    assert j["status"] == "failed"
    st = client.get("/api/github").json()
    assert st["connected"] is True and st["last_error"] == "GitHub /user/repos failed: HTTP 502"
    assert j["error"].endswith(st["last_error"])

    gh_api.repos_response = None
    assert jobs.get_job(jobs.submit("github_refresh"))["status"] == "succeeded"
    assert client.get("/api/github").json()["last_error"] is None
