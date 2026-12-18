"""Request checks in auth.py through the real app: Host allowlist (DNS rebinding), cross-site browser
requests (CSRF, embedding the API), anti-framing headers, the owner always being allowed, and failing
"Ask this paper" questions a restart interrupted (app lifespan)."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from research_assist import auth, config, db, papers

LOOPBACK = ("127.0.0.1", 40000)
TS_HOST = "server.example-tailnet.ts.net"
PUBLIC_URL = f"https://{TS_HOST}:8484"
OWNER = "owner@example.com"
# What `tailscale serve` forwards for the owner's own devices (it keeps the browser's Host).
SERVE = {"Host": f"{TS_HOST}:8484", "Tailscale-User-Login": OWNER, "X-Forwarded-For": "100.64.0.2"}
# The SPA's own fetch() calls.
SPA_GET = {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}
SPA_POST = {**SPA_GET, "Origin": PUBLIC_URL}
# An auto-submitted <form method=POST> on another site.
CROSS_FORM = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
              "Sec-Fetch-Dest": "document", "Content-Type": "application/x-www-form-urlencoded"}
# <img src=...> on another site.
CROSS_IMG = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "image"}
FRAME_HEADERS = {"x-frame-options": "DENY", "content-security-policy": "frame-ancestors 'none'"}


@pytest.fixture
def make_app(monkeypatch, fake_claude):
    """Factory for the real app with auth on (RA_AUTH=tailscale unless mode= says otherwise, none with dev=True);
    use as a context manager (runs lifespan)."""
    auth.reset_owner_cache()
    monkeypatch.setattr(auth, "owner_login", lambda: OWNER)
    monkeypatch.setattr(auth, "node_dns_name", lambda: None)

    @contextmanager
    def make(*, dev=False, public_url: str | None = PUBLIC_URL, base_url="http://127.0.0.1:8484", mode="tailscale"):
        monkeypatch.setenv("RA_DEV_NO_AUTH", "1" if dev else "0")
        monkeypatch.setenv("RA_AUTH", mode)
        # "" rather than delenv: config re-reads <repo>/.env (install.sh puts RA_PUBLIC_URL there) without
        # overriding variables that are set, so an empty value keeps "no public URL" hermetic.
        monkeypatch.setenv("RA_PUBLIC_URL", public_url or "")
        config.reset_config()
        from research_assist.app import create_app

        with TestClient(create_app(), client=LOOPBACK, base_url=base_url) as c:
            yield c

    yield make
    auth.reset_owner_cache()


def _paper() -> str:
    pid, _ = papers.upsert_paper({"arxiv_id": "1706.03762", "title": "Attention Is All You Need", "source": "manual",
                                  "notes": "private notes"}, origin="ui", status="to_read")
    return pid


# ------------------------------------------------------------------------------------------------
# Host allowlist (DNS rebinding)
# ------------------------------------------------------------------------------------------------
def test_rebinding_host_is_refused_before_any_identity(make_app):
    _paper()
    with make_app(base_url="http://rebind.evil.example:8484") as c:
        r = c.get("/api/me")
        assert r.status_code == 421 and "rebind.evil.example" in r.json()["detail"]
        assert c.get("/api/papers/1706.03762").status_code == 421
        # a rebound page is same-origin to the browser, so it can also forge the serve identity header
        forged = {"Tailscale-User-Login": OWNER, "Origin": "http://rebind.evil.example:8484",
                  "Sec-Fetch-Site": "same-origin"}
        assert c.get("/api/me", headers=forged).status_code == 421
        assert c.put("/api/settings", json={"allowed_logins": ["mallory@evil.example"]},
                      headers=forged).status_code == 421
        assert c.post("/api/papers/bulk", json={"ids": ["1706.03762"], "status": "archived"},
                      headers=forged).status_code == 421
    assert db.get_settings().allowed_logins == []
    assert papers.get_paper("1706.03762")["status"] == "to_read"


@pytest.mark.parametrize("host", ["127.0.0.1:8484", "127.0.0.1", "localhost:8484", "LOCALHOST.:8484",
                                  "localhost:5173", "[::1]:8484", "[::1]"])
def test_loopback_hosts_are_local(make_app, host):
    with make_app() as c:
        r = c.get("/api/me", headers={"Host": host})
        assert r.status_code == 200 and r.json()["via"] == "local"


@pytest.mark.parametrize("host", [f"{TS_HOST}:8484", TS_HOST, f"{TS_HOST.upper()}.:8484"])
def test_public_url_host_allowed_for_serve(make_app, host):
    with make_app() as c:
        r = c.get("/api/me", headers={**SERVE, "Host": host})
        assert r.status_code == 200 and r.json()["login"] == OWNER and r.json()["via"] == "tailscale"


@pytest.mark.parametrize("host", ["server.example-tailnet.ts.net.evil.example", "evil.example", "127.0.0.2:8484",
                                  "192.168.1.5:8484", "localhost.evil.example", "localhost:8484@evil.example",
                                  "localhost:abc", "evil.example/localhost"])
def test_other_hosts_refused(make_app, host):
    with make_app() as c:
        assert c.get("/api/me", headers={"Host": host}).status_code == 421
        assert c.get("/api/me", headers={**SERVE, "Host": host}).status_code == 421


def test_tailnet_name_fallback_without_public_url(make_app, monkeypatch):
    calls = []

    def dns():
        calls.append(1)
        return TS_HOST

    monkeypatch.setattr(auth, "node_dns_name", dns)
    with make_app(public_url=None) as c:
        assert c.get("/api/me", headers=SERVE).json()["via"] == "tailscale"
        assert c.get("/api/me", headers={**SERVE, "Host": "other.example-tailnet.ts.net:8484"}).status_code == 421
        n = len(calls)
        assert c.get("/api/me").json()["via"] == "local"   # loopback names never ask tailscale
        assert len(calls) == n


def test_unknown_tailnet_name_refuses_serve_host_without_public_url(make_app):
    with make_app(public_url=None) as c:
        assert c.get("/api/me", headers=SERVE).status_code == 421


def test_health_ignores_host(make_app):
    with make_app(base_url="http://rebind.evil.example:8484") as c:
        assert c.get("/api/health").status_code == 200


def test_missing_host_header_refused(monkeypatch):
    monkeypatch.setenv("RA_DEV_NO_AUTH", "0")
    config.reset_config()
    sent: list[dict] = []

    async def app(scope, receive, send):  # pragma: no cover - must not be reached
        raise AssertionError("request got through")

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/api/me", "headers": [], "client": LOOPBACK}
    asyncio.run(auth.AuthMiddleware(app)(scope, None, send))
    assert sent[0]["status"] == 421


@pytest.mark.parametrize(("raw", "name"), [
    ("LOCALHOST.:8484", "localhost"), ("[::1]:8484", "::1"), ("127.0.0.1", "127.0.0.1"),
    (f"{TS_HOST}.", TS_HOST), ("localhost:8484@evil.example", None), ("localhost:abc", None),
    ("a/b", None), ("", None), (None, None), ("::1", None),
])
def test_host_name_parsing(raw, name):
    assert auth._host_name(raw) == name


def test_dev_mode_keeps_host_and_cross_site_checks(make_app):
    with make_app(dev=True, base_url="http://testserver") as c:
        assert c.get("/api/me").json()["via"] == "dev"
        assert c.get("/api/me", headers={"Host": "localhost:5173"}).json()["via"] == "dev"   # Vite dev proxy
        assert c.put("/api/settings", json={"brief_enabled": False}, headers=CROSS_FORM).status_code == 403
        assert c.put("/api/settings", json={"brief_enabled": False}).status_code == 200


def test_dev_mode_refuses_rebinding_host(make_app):
    """A dev server (RA_DEV_NO_AUTH=1) admits every loopback client and may share the real data dir, so a
    DNS-rebound page (same-origin to the browser, so Origin and Sec-Fetch-Site look fine) must still get 421."""
    _paper()
    rebound = {"Origin": "http://rebind.evil.example:8495", "Sec-Fetch-Site": "same-origin"}
    with make_app(dev=True, base_url="http://rebind.evil.example:8495") as c:
        assert c.get("/api/me", headers=rebound).status_code == 421
        assert c.get("/api/papers/1706.03762", headers=rebound).status_code == 421
        assert c.put("/api/settings", json={"allowed_logins": ["mallory@evil.example"]},
                     headers=rebound).status_code == 421
        assert c.post("/api/papers/bulk", json={"ids": ["1706.03762"], "status": "archived"},
                      headers=rebound).status_code == 421
    assert db.get_settings().allowed_logins == []
    assert papers.get_paper("1706.03762")["status"] == "to_read"


@pytest.mark.parametrize("dev", [True, False])
def test_testserver_host_only_under_pytest(make_app, monkeypatch, dev):
    with make_app(dev=dev, base_url="http://testserver") as c:
        assert c.get("/api/me").status_code == 200
        monkeypatch.delenv("PYTEST_CURRENT_TEST")
        assert c.get("/api/me").status_code == 421
        assert c.get("/api/me", headers={"Host": "127.0.0.1:8495"}).status_code == 200


def test_no_public_url_ignores_deployed_dotenv(make_app, monkeypatch, tmp_path):
    """install.sh writes RA_PUBLIC_URL to <repo>/.env; config re-reads that file on every reset, so the
    no-public-URL tests must not depend on it being absent."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env").write_text(f"RA_PUBLIC_URL={PUBLIC_URL}\n")
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    with make_app(public_url=None) as c:
        assert config.get_config().public_url is None
        assert c.get("/api/me", headers=SERVE).status_code == 421
    with make_app() as c:
        assert c.get("/api/me", headers=SERVE).json()["via"] == "tailscale"


# ------------------------------------------------------------------------------------------------
# Cross-site writes (CSRF)
# ------------------------------------------------------------------------------------------------
def test_cross_site_form_post_cannot_disconnect(make_app):
    config.write_secret("zotero_api_key", "k" * 24)
    config.write_secret("github_token", "ghp_x")
    with make_app() as c:
        for path in ("/api/zotero/disconnect", "/api/github/disconnect", "/api/jobs/interests_suggest"):
            r = c.post(path, headers={**SERVE, **CROSS_FORM}, content=b"")
            assert r.status_code == 403, path
            assert "refused" in r.json()["detail"]
        assert config.read_secret("zotero_api_key") == "k" * 24
        assert config.read_secret("github_token") == "ghp_x"
        assert db.conn().execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
        # the SPA's own same-origin request still works
        assert c.post("/api/zotero/disconnect", headers={**SERVE, **SPA_POST}).status_code == 200
    assert config.read_secret("zotero_api_key") is None


@pytest.mark.parametrize("headers", [
    {"Origin": "https://evil.example"},                               # old browser: Origin only
    {"Origin": "null"},                                               # sandboxed iframe / opaque origin
    {"Origin": f"http://{TS_HOST}:9999"},                             # another port is another origin
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},                                  # e.g. another *.ts.net host
    {"Origin": PUBLIC_URL, "Sec-Fetch-Site": "same-site"},
])
def test_unsafe_methods_refuse_foreign_origins(make_app, headers):
    with make_app() as c:
        for method in ("PUT", "PATCH", "DELETE"):
            r = c.request(method, "/api/settings", json={"brief_enabled": False}, headers={**SERVE, **headers})
            assert r.status_code == 403, method
    assert db.get_settings().brief_enabled is True


@pytest.mark.parametrize("headers", [
    SPA_POST,                                                          # the SPA
    {"Sec-Fetch-Site": "none"},                                        # user-initiated
    {},                                                                # curl / scripts: no browser headers
])
def test_same_origin_and_non_browser_writes_allowed(make_app, headers):
    with make_app() as c:
        r = c.put("/api/settings", json={"brief_enabled": False}, headers={**SERVE, **headers})
        assert r.status_code == 200 and r.json()["brief_enabled"] is False


@pytest.mark.parametrize("headers", [
    SPA_POST,                                                          # keepalive fetch (page-hide flush)
    {**SPA_POST, "Sec-Fetch-Mode": "no-cors"},                         # beacon-style same-origin request
    {"Origin": "http://localhost:5173", "Host": "localhost:5173",       # Vite dev proxy keeps the Host
     "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"},
])
def test_autosave_flushes_pass_the_request_checks(make_app, headers):
    """The notes/description page-hide flushes are same-origin PATCHes and must not be refused."""
    _paper()
    with make_app() as c:
        r = c.patch("/api/papers/1706.03762", json={"notes": "flushed on pagehide"}, headers={**SERVE, **headers})
        assert r.status_code == 200 and r.json()["notes"] == "flushed on pagehide"


def test_local_write_with_local_origin(make_app):
    with make_app() as c:
        r = c.put("/api/settings", json={"brief_enabled": False},
                  headers={"Origin": "http://127.0.0.1:8484", "Sec-Fetch-Site": "same-origin"})
        assert r.status_code == 200
        r = c.put("/api/settings", json={"brief_enabled": True},
                  headers={"Origin": "http://localhost:8484", "Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 403


# ------------------------------------------------------------------------------------------------
# Cross-site reads of the API (subresources start claude sessions)
# ------------------------------------------------------------------------------------------------
def test_cross_site_img_cannot_start_claude(make_app, fake_claude):
    _paper()
    with make_app() as c:
        for i in range(3):
            r = c.get(f"/api/papers/1706.03762/overview?refresh=true&_={i}", headers={**SERVE, **CROSS_IMG})
            assert r.status_code == 403
        r = c.get("/api/discover/feed?kind=for_you&limit=7", headers={**SERVE, **CROSS_IMG})
        assert r.status_code == 403
    assert fake_claude.calls == []


@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "empty"},  # fetch no-cors
    {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"},
    {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"},  # no click
    {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe",
     "Sec-Fetch-User": "?1"},
    *({"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": d}
      for d in ("image", "script", "style", "iframe", "frame", "object", "embed", "audio", "video", "track", "font")),
])
def test_api_reads_refused_as_subresources(make_app, headers):
    _paper()
    with make_app() as c:
        r = c.get("/api/papers/1706.03762", headers={**SERVE, **headers})
        assert r.status_code == 403
        assert "private notes" not in r.text


@pytest.mark.parametrize("headers", [
    SPA_GET,
    {"Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-User": "?1"},
    {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document",
     "Sec-Fetch-User": "?1"},                                         # a clicked link (e.g. the copied .bib URL)
    {},                                                                # curl, PWA, old clients
])
def test_api_reads_allowed(make_app, headers):
    _paper()
    with make_app() as c:
        r = c.get("/api/papers/1706.03762", headers={**SERVE, **headers})
        assert r.status_code == 200 and r.json()["notes"] == "private notes"


def test_feed_and_spa_stay_reachable_cross_site(make_app):
    with make_app() as c:
        r = c.get("/feed/briefs.atom", headers={**SERVE, "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors",
                                                "Sec-Fetch-Dest": "empty"})
        assert r.status_code == 200 and "atom" in r.headers["content-type"]


# ------------------------------------------------------------------------------------------------
# Anti-framing headers on every response
# ------------------------------------------------------------------------------------------------
def test_frame_headers_everywhere(make_app, monkeypatch, tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>RA</title>")
    (dist / "assets" / "app.js").write_text("console.log(1)")
    monkeypatch.setenv("RA_FRONTEND_DIST", str(dist))
    with make_app() as c:
        responses = [
            c.get("/settings", headers={**SERVE, "Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "cross-site"}),
            c.get("/", headers=SERVE),
            c.get("/assets/app.js", headers=SERVE),
            c.get("/api/me", headers=SERVE),
            c.get("/api/health"),
            c.get("/api/nope", headers=SERVE),
            c.get("/api/me", headers={"Host": "evil.example"}),                     # 421
            c.put("/api/settings", json={}, headers={**SERVE, **CROSS_FORM}),        # 403
            c.get("/api/me", headers={**SERVE, "Tailscale-User-Login": "stranger@x"}),  # 403
        ]
    assert [r.status_code for r in responses] == [200, 200, 200, 200, 200, 404, 421, 403, 403]
    assert "<title>RA</title>" in responses[0].text
    for r in responses:
        for k, v in FRAME_HEADERS.items():
            assert r.headers.get(k) == v, (r.request.url, k)


# ------------------------------------------------------------------------------------------------
# The node's owner is always allowed
# ------------------------------------------------------------------------------------------------
def test_allowed_logins_cannot_lock_out_the_owner(make_app):
    with make_app() as c:
        r = c.put("/api/settings", json={"allowed_logins": ["friend@example.com"]}, headers=SERVE)
        assert r.status_code == 200
        assert c.get("/api/me", headers=SERVE).json()["login"] == OWNER
        friend = {**SERVE, "Tailscale-User-Login": "Friend@Example.com"}
        assert c.get("/api/me", headers=friend).status_code == 200
        assert c.get("/api/me", headers={**SERVE, "Tailscale-User-Login": "x@y"}).status_code == 403
        c.put("/api/settings", json={"allowed_logins": []}, headers=SERVE)
        assert c.get("/api/me", headers=friend).status_code == 403
        assert c.get("/api/me", headers=SERVE).status_code == 200


# ------------------------------------------------------------------------------------------------
# Startup fails "Ask this paper" questions a restart interrupted
# ------------------------------------------------------------------------------------------------
def test_startup_fails_interrupted_questions(make_app):
    pid = _paper()
    earlier = (datetime.now(UTC) - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    c0 = db.conn()
    job_id = c0.execute(
        "INSERT INTO jobs(kind, status, created_at, started_at) VALUES ('paper_ask', 'running', ?, ?)",
        (earlier, earlier),
    ).lastrowid
    c0.execute("INSERT INTO paper_qa(paper_id, question, status, job_id, created_at) VALUES (?, 'q1?', 'running', ?, ?)",
               (pid, job_id, earlier))
    c0.execute("INSERT INTO paper_qa(paper_id, question, status, created_at) VALUES (?, 'q2?', 'running', ?)",
               (pid, earlier))
    c0.execute("INSERT INTO paper_qa(paper_id, question, answer_md, status, created_at) "
               "VALUES (?, 'q3?', 'yes', 'ready', ?)", (pid, earlier))
    with make_app() as c:
        qa = {q["question"]: q for q in c.get(f"/api/papers/{pid}").json()["qa"]}
    assert qa["q1?"]["status"] == "failed" and "restart" in qa["q1?"]["error"]
    assert qa["q2?"]["status"] == "failed"
    assert qa["q3?"]["status"] == "ready" and qa["q3?"]["error"] is None
    assert db.conn().execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()[0] == "failed"
