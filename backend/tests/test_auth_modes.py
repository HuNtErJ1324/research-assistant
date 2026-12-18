"""auth.py modes besides tailscale (test_core_auth.py): local (the default), token and none, plus the
config checks that refuse an open server (config.check_bind) and the mode in /api/me and /api/status."""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from research_assist import auth, config
from research_assist.models import Me

LOOPBACK = ("127.0.0.1", 40000)
LAN = ("192.168.1.20", 5000)
DOCKER_GATEWAY = ("172.17.0.1", 5000)
TOKEN = "s3cret-token-for-tests"
CROSS_FORM = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
              "Sec-Fetch-Dest": "document"}
HTML = {"Accept": "text/html,application/xhtml+xml"}


@pytest.fixture
def make_client(monkeypatch):
    """TestClient over a tiny app behind the middleware, in RA_AUTH=`mode`."""
    calls: list[str] = []
    monkeypatch.setattr(auth, "node_dns_name", lambda: calls.append("tailscale") or None)

    def make(mode: str, client=LOOPBACK, token: str | None = TOKEN, base_url="http://127.0.0.1:8484"):
        monkeypatch.setenv("RA_DEV_NO_AUTH", "0")
        monkeypatch.setenv("RA_AUTH", mode)
        if token is None:
            monkeypatch.delenv("RA_TOKEN", raising=False)
        else:
            monkeypatch.setenv("RA_TOKEN", token)
        config.reset_config()
        app = FastAPI()
        app.add_middleware(auth.AuthMiddleware)

        @app.get("/api/health")
        def health():
            return {"ok": True}

        @app.get("/api/me")
        def me(request: Request):
            ident = getattr(request.state, "identity", None)
            assert isinstance(ident, Me)
            return ident.model_dump()

        @app.put("/api/settings")
        def put(request: Request):
            return {"ok": True}

        @app.post("/mcp")
        def mcp(request: Request):
            return {"ok": getattr(request.state, "identity").via}

        @app.get("/{path:path}")
        def spa(path: str):
            return HTMLResponse("<html>app</html>")

        return TestClient(app, client=client, base_url=base_url, follow_redirects=False)

    make.tailscale_calls = calls
    return make


# ------------------------------------------------------------------------------------------------
# local (default)
# ------------------------------------------------------------------------------------------------
def test_local_is_the_default(monkeypatch):
    monkeypatch.delenv("RA_AUTH", raising=False)
    config.reset_config()
    assert config.get_config().auth_mode == "local"


def test_local_allows_this_machine_only(make_client):
    r = make_client("local").get("/api/me")
    assert r.status_code == 200 and r.json()["via"] == "local" and r.json()["auth"] == "local"
    assert make_client("local", client=("::1", 1)).get("/api/me").json()["via"] == "local"
    for client in (LAN, DOCKER_GATEWAY):
        r = make_client("local", client=client).get("/api/me")
        assert r.status_code == 403 and "RA_AUTH=local" in r.json()["detail"]


@pytest.mark.parametrize("header", [
    {"Tailscale-User-Login": "owner@example.com"}, {"X-Forwarded-For": "100.64.0.9"}, {"Forwarded": "for=x"},
])
def test_local_refuses_proxied_requests(make_client, header):
    """A reverse proxy (or `tailscale serve`) on this machine connects from loopback: its requests are not local."""
    r = make_client("local").get("/api/me", headers=header)
    assert r.status_code == 403


def test_local_never_asks_tailscale_about_hosts(make_client):
    c = make_client("local")
    assert c.get("/api/me", headers={"Host": "server.example-tailnet.ts.net"}).status_code == 421
    assert make_client.tailscale_calls == []


# ------------------------------------------------------------------------------------------------
# token
# ------------------------------------------------------------------------------------------------
def test_token_api_needs_the_token(make_client):
    c = make_client("token", client=LAN)
    r = c.get("/api/me")
    assert r.status_code == 401 and "RA_AUTH=token" in r.json()["detail"]
    assert r.headers["www-authenticate"].startswith("Bearer")
    assert c.get("/api/me", headers={"Authorization": "Bearer wrong"}).status_code == 401
    r = c.get("/api/me", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200 and r.json()["via"] == "token" and r.json()["auth"] == "token"
    assert c.get("/api/me", headers={"Cookie": f"{auth.TOKEN_COOKIE}={TOKEN}"}).json()["via"] == "token"
    assert c.get("/api/health").status_code == 200


def test_token_is_required_from_loopback_too(make_client):
    assert make_client("token").get("/api/me").status_code == 401


def test_token_for_mcp_clients(make_client):
    c = make_client("token", client=LAN)
    assert c.post("/mcp", json={}).status_code == 401
    assert c.post("/mcp", json={}, headers={"Authorization": f"Bearer {TOKEN}"}).json() == {"ok": "token"}


def test_token_link_sets_cookie_and_strips_the_token(make_client):
    c = make_client("token", client=LAN)
    r = c.get(f"/library?status=reading&token={TOKEN}", headers=HTML)
    assert r.status_code == 303 and r.headers["location"] == "/library?status=reading"
    cookie = r.headers["set-cookie"]
    assert f"{auth.TOKEN_COOKIE}={TOKEN}" in cookie and "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert c.get(f"/?token={TOKEN}").headers["location"] == "/"
    # a wrong token in the link is not accepted
    c.cookies.clear()
    r = c.get("/?token=nope", headers=HTML)
    assert r.status_code == 401 and "text/html" in r.headers["content-type"]


def test_token_in_query_works_for_feeds_and_scripts(make_client):
    c = make_client("token", client=LAN)
    assert c.get(f"/api/me?token={TOKEN}").json()["via"] == "token"
    assert c.get("/api/me?token=nope").status_code == 401


def test_access_log_never_shows_the_token():
    """uvicorn logs every request with its query string; sign-in links and feed URLs carry the token."""
    import logging

    auth.redact_access_log()
    auth.redact_access_log()                        # idempotent
    logger = logging.getLogger("uvicorn.access")
    assert sum(isinstance(f, auth.RedactTokenFilter) for f in logger.filters) == 1
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5000", "GET", f"/library?status=reading&token={TOKEN}&x=1", "1.1", 303),
                               None)
    assert all(f.filter(record) for f in logger.filters)
    line = record.getMessage()
    assert TOKEN not in line and "/library?status=reading&token=[redacted]&x=1" in line
    plain = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                              ("127.0.0.1:5000", "GET", "/api/papers?q=tokenizer", "1.1", 200), None)
    assert all(f.filter(plain) for f in logger.filters) and "q=tokenizer" in plain.getMessage()


def test_token_sign_in_page_and_form(make_client):
    c = make_client("token", client=LAN)
    page = c.get("/projects/1", headers=HTML)
    assert page.status_code == 401 and 'name="token"' in page.text and 'value="/projects/1"' in page.text
    assert TOKEN not in page.text
    bad = c.post(auth.LOGIN_PATH, data={"token": "nope", "next": "/projects/1"})
    assert bad.status_code == 401 and "not right" in bad.text
    ok = c.post(auth.LOGIN_PATH, data={"token": TOKEN, "next": "/projects/1"})
    assert ok.status_code == 303 and ok.headers["location"] == "/projects/1"
    assert f"{auth.TOKEN_COOKIE}={TOKEN}" in ok.headers["set-cookie"]
    # never redirects to another site after signing in
    evil = c.post(auth.LOGIN_PATH, data={"token": TOKEN, "next": "//evil.example/x"})
    assert evil.headers["location"] == "/"
    out = c.get(auth.LOGOUT_PATH)
    assert out.status_code == 303 and "Max-Age=0" in out.headers["set-cookie"]


def test_token_sign_in_form_is_csrf_checked(make_client):
    c = make_client("token", client=LAN)
    r = c.post(auth.LOGIN_PATH, data={"token": TOKEN}, headers=CROSS_FORM)
    assert r.status_code == 403


def test_token_generated_once_and_kept(make_client, app_env):
    make_client("token", token=None)
    first = auth.access_token()
    assert len(first) >= 24
    config.reset_config()
    assert auth.access_token() == first
    stored = json.loads(config.get_config().secrets_path.read_text(encoding="utf-8"))
    assert stored[auth.TOKEN_SECRET_KEY] == first


def test_token_mode_keeps_host_and_cross_site_checks(make_client):
    c = make_client("token", client=LAN)
    bearer = {"Authorization": f"Bearer {TOKEN}"}
    assert c.get("/api/me", headers={**bearer, "Host": "rebind.evil.example"}).status_code == 421
    assert c.put("/api/settings", headers={**bearer, **CROSS_FORM}).status_code == 403
    assert c.get("/api/me", headers=bearer).headers["x-frame-options"] == "DENY"


# ------------------------------------------------------------------------------------------------
# none (the container)
# ------------------------------------------------------------------------------------------------
def test_none_admits_any_peer_but_keeps_the_checks(make_client):
    c = make_client("none", client=DOCKER_GATEWAY, base_url="http://localhost:8484")
    r = c.get("/api/me")
    assert r.status_code == 200 and r.json()["via"] == "none" and r.json()["auth"] == "none"
    # a LAN address in Host (the port published beyond loopback) is refused unless RA_PUBLIC_URL names it
    assert c.get("/api/me", headers={"Host": "192.168.1.5:8484"}).status_code == 421
    assert c.put("/api/settings", headers=CROSS_FORM).status_code == 403
    assert c.get("/api/me").headers["content-security-policy"] == "frame-ancestors 'none'"


@pytest.mark.parametrize(("mode", "host", "container", "ok"), [
    ("none", "0.0.0.0", False, False),
    ("none", "192.168.1.5", False, False),
    ("none", "0.0.0.0", True, True),
    ("none", "127.0.0.1", False, True),
    ("none", "localhost", False, True),
    ("none", "::1", False, True),
    ("local", "0.0.0.0", False, True),
    ("token", "0.0.0.0", False, True),
])
def test_open_server_refused_unless_loopback_or_container(monkeypatch, mode, host, container, ok):
    monkeypatch.setenv("RA_AUTH", mode)
    monkeypatch.setenv("RA_DEV_NO_AUTH", "0")
    monkeypatch.setenv("RA_IN_CONTAINER", "1" if container else "0")
    config.reset_config()
    cfg = config.get_config()
    if ok:
        cfg.check_bind(host)
    else:
        with pytest.raises(config.ConfigError, match="RA_AUTH=none"):
            cfg.check_bind(host)


def test_unknown_mode_refused(monkeypatch):
    monkeypatch.setenv("RA_AUTH", "open")
    config.reset_config()
    with pytest.raises(config.ConfigError, match="RA_AUTH"):
        config.get_config()


# ------------------------------------------------------------------------------------------------
# The real app
# ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("mode", ["local", "tailscale"])
def test_mode_in_me_and_status(monkeypatch, fake_claude, mode):
    monkeypatch.setenv("RA_DEV_NO_AUTH", "0")
    monkeypatch.setenv("RA_AUTH", mode)
    monkeypatch.setattr(auth, "owner_login", lambda: None)
    monkeypatch.setattr(auth, "node_dns_name", lambda: None)
    config.reset_config()
    from research_assist.app import create_app

    with TestClient(create_app(), client=LOOPBACK, base_url="http://127.0.0.1:8484") as c:
        assert c.get("/api/me").json()["auth"] == mode
        assert c.get("/api/status").json()["auth_mode"] == mode
