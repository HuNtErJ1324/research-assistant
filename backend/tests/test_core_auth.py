"""auth.py: every branch of the Tailscale identity middleware (RA_AUTH=tailscale), and owner_login().
The other modes (local, token, none) are in test_auth_modes.py."""

from __future__ import annotations

import json
import subprocess

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from research_assist import auth, config, db
from research_assist.models import Me

LOOPBACK = ("127.0.0.1", 40000)


@pytest.fixture
def make_client(monkeypatch):
    """TestClient over a tiny app with the middleware; auth enabled unless dev=True."""
    auth.reset_owner_cache()
    monkeypatch.setattr(auth, "owner_login", lambda: "Owner@GitHub")
    monkeypatch.setattr(auth, "node_dns_name", lambda: None)

    def make(client=LOOPBACK, dev=False, mode="tailscale"):
        monkeypatch.setenv("RA_DEV_NO_AUTH", "1" if dev else "0")
        monkeypatch.setenv("RA_AUTH", mode)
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

        return TestClient(app, client=client, base_url="http://127.0.0.1:8484")

    yield make
    auth.reset_owner_cache()


TS = {"Tailscale-User-Login": "owner@github", "Tailscale-User-Name": "Owner Name",
      "Tailscale-User-Profile-Pic": "https://pic", "X-Forwarded-For": "100.64.0.2"}


def test_dev_flag_allows_everything(make_client):
    c = make_client(client=("192.168.1.5", 1), dev=True)
    r = c.get("/api/me", headers={"X-Forwarded-For": "1.2.3.4"})
    assert r.status_code == 200 and r.json()["via"] == "dev"


def test_owner_login_allowed_case_insensitive(make_client):
    r = make_client().get("/api/me", headers=TS)
    assert r.status_code == 200
    assert r.json() == {"login": "owner@github", "name": "Owner Name", "profile_pic": "https://pic", "via": "tailscale",
                        "auth": "tailscale"}


def test_other_login_denied(make_client):
    r = make_client().get("/api/me", headers={**TS, "Tailscale-User-Login": "friend@github"})
    assert r.status_code == 403
    assert "friend@github" in r.json()["detail"]


def test_allowed_logins_list(make_client):
    db.update_settings({"allowed_logins": ["Friend@GitHub", " "]})
    c = make_client()
    assert c.get("/api/me", headers={**TS, "Tailscale-User-Login": "friend@github"}).status_code == 200
    assert c.get("/api/me", headers={**TS, "Tailscale-User-Login": "stranger@github"}).status_code == 403
    # the list adds logins: the node's owner stays allowed even when they aren't listed
    assert c.get("/api/me", headers=TS).status_code == 200


def test_unknown_owner_denies_tailscale_requests(make_client, monkeypatch):
    monkeypatch.setattr(auth, "owner_login", lambda: None)
    assert make_client().get("/api/me", headers=TS).status_code == 403


def test_empty_login_header_denied(make_client):
    assert make_client().get("/api/me", headers={**TS, "Tailscale-User-Login": ""}).status_code == 403


def test_local_loopback_without_proxy_headers(make_client):
    r = make_client().get("/api/me")
    assert r.status_code == 200 and r.json() == {"login": None, "name": None, "profile_pic": None, "via": "local",
                                                 "auth": "tailscale"}
    r6 = make_client(client=("::1", 1)).get("/api/me")
    assert r6.status_code == 200 and r6.json()["via"] == "local"


@pytest.mark.parametrize("header", [
    {"X-Forwarded-For": "100.64.0.9"}, {"Forwarded": "for=100.64.0.9"}, {"Tailscale-User-Name": "x"},
    {"X-Forwarded-Proto": "https"},
])
def test_forwarded_without_login_denied(make_client, header):
    r = make_client().get("/api/me", headers=header)
    assert r.status_code == 403 and r.json()["detail"]


def test_non_loopback_denied_even_with_identity_headers(make_client):
    c = make_client(client=("192.168.1.20", 5000))
    assert c.get("/api/me").status_code == 403
    assert c.get("/api/me", headers=TS).status_code == 403


def test_health_always_allowed(make_client):
    c = make_client(client=("192.168.1.20", 5000))
    assert c.get("/api/health", headers={"X-Forwarded-For": "1.2.3.4"}).status_code == 200
    assert make_client().get("/api/health", headers={**TS, "Tailscale-User-Login": "intruder@x"}).status_code == 200


def test_real_app_uses_middleware(client):
    assert client.get("/api/me").json()["via"] == "dev"


# ------------------------------------------------------------------------------------------------
# owner_login
# ------------------------------------------------------------------------------------------------
STATUS_JSON = {"Self": {"UserID": 123456, "HostName": "server"},
               "User": {"123456": {"ID": 123456, "LoginName": "owner@github", "DisplayName": "Owner"}}}


@pytest.fixture
def fake_tailscale(monkeypatch):
    auth.reset_owner_cache()
    state = {"calls": 0, "stdout": json.dumps(STATUS_JSON), "raise": None}

    def run(argv, **kw):
        state["calls"] += 1
        assert argv[1:] == ["status", "--json"]
        if state["raise"]:
            raise state["raise"]
        return subprocess.CompletedProcess(argv, 0, stdout=state["stdout"], stderr="")

    monkeypatch.setattr(auth.subprocess, "run", run)
    yield state
    auth.reset_owner_cache()


def test_owner_login_parses_and_caches(fake_tailscale):
    assert auth.owner_login() == "owner@github"
    assert auth.owner_login() == "owner@github"
    assert fake_tailscale["calls"] == 1


@pytest.mark.parametrize("failure", ["not json", json.dumps({"Self": {}}), json.dumps({"Self": {"UserID": 1}, "User": {}})])
def test_owner_login_none_on_bad_output(fake_tailscale, failure):
    fake_tailscale["stdout"] = failure
    assert auth.owner_login() is None


def test_owner_login_none_when_binary_missing(fake_tailscale):
    fake_tailscale["raise"] = FileNotFoundError("tailscale")
    assert auth.owner_login() is None
    fake_tailscale["raise"] = subprocess.TimeoutExpired("tailscale", 5)
    auth.reset_owner_cache()
    assert auth.owner_login() is None


def test_node_dns_name_shares_the_status_call(fake_tailscale):
    fake_tailscale["stdout"] = json.dumps({**STATUS_JSON, "Self": {**STATUS_JSON["Self"], "DNSName": "Server.Tail1.TS.net."}})
    assert auth.node_dns_name() == "server.tail1.ts.net"
    assert auth.owner_login() == "owner@github"
    assert fake_tailscale["calls"] == 1


def test_node_dns_name_none_when_missing(fake_tailscale):
    assert auth.node_dns_name() is None
    assert auth.owner_login() == "owner@github"   # a status without DNSName still names the owner
    fake_tailscale["raise"] = FileNotFoundError("tailscale")
    auth.reset_owner_cache()
    assert auth.node_dns_name() is None
