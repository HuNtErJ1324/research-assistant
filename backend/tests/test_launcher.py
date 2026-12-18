"""`research-assist up` (launcher.py): when the web app needs a build (and a Node.js that can build it),
refusing to start on a busy port or an unsafe bind, and what `serve` says in the container."""

from __future__ import annotations

import os
import socket

import pytest

from research_assist import claude_cli, config, launcher
from research_assist.__main__ import main


@pytest.fixture(autouse=True)
def never_serve(monkeypatch):
    """These tests check what happens before the server starts; never let one start it."""
    import uvicorn

    def refuse(*_a, **_k):
        raise AssertionError("uvicorn.run was called")

    monkeypatch.setattr(uvicorn, "run", refuse)


def _touch(path, mtime: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    os.utime(path, (mtime, mtime))


def test_build_needed_when_dist_is_missing_or_older_than_the_sources(tmp_path):
    fe = tmp_path / "frontend"
    dist = fe / "dist"
    _touch(fe / "src" / "main.tsx", 1000)
    _touch(fe / "package.json", 1000)
    assert launcher.build_needed(dist, fe)                       # never built
    _touch(dist / "index.html", 2000)
    assert not launcher.build_needed(dist, fe)                   # built after the last change
    _touch(fe / "src" / "pages" / "Today.tsx", 3000)
    assert launcher.build_needed(dist, fe)                       # a source changed since


def test_a_dist_from_elsewhere_is_served_as_it_is(tmp_path, monkeypatch):
    dist = tmp_path / "prebuilt"
    monkeypatch.setenv("RA_FRONTEND_DIST", str(dist))
    config.reset_config()
    monkeypatch.setattr(launcher, "build_frontend", lambda *a, **k: (_ for _ in ()).throw(AssertionError("built")))
    assert not launcher.ensure_frontend(config.get_config(), build=True)
    _touch(dist / "index.html", 1000)
    assert launcher.ensure_frontend(config.get_config(), build=True)


def test_up_refuses_a_busy_port(monkeypatch, capsys):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        assert not launcher.port_free("127.0.0.1", port)
        code = launcher.up(config.get_config(), host="127.0.0.1", port=port, open_browser=False, build=False)
    assert code == 1
    assert "in use" in capsys.readouterr().err


def test_up_refuses_an_open_bind_without_auth(monkeypatch, capsys):
    monkeypatch.setenv("RA_AUTH", "none")
    monkeypatch.delenv("RA_DEV_NO_AUTH")
    config.reset_config()
    code = launcher.up(config.get_config(), host="0.0.0.0", port=18499, open_browser=False, build=False)
    assert code == 2
    assert "RA_AUTH=none" in capsys.readouterr().err


@pytest.mark.parametrize(("version", "ok"), [
    ("v22.13.0", True), ("v22.12.0", True), ("v22.11.0", False), ("v20.19.1", True), ("v20.18.3", False),
    ("v18.20.4", False), ("v24.1.0", True), ("v21.7.3", False), ("something else", True),
])
def test_node_versions_the_build_tools_accept(version, ok):
    assert launcher.node_supported(version) is ok


def test_an_old_node_is_named_instead_of_failing_mid_build(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(launcher.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(launcher, "_node_version", lambda: "v20.11.0")
    monkeypatch.setattr(launcher.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran npm")))
    assert not launcher.build_frontend(tmp_path)
    assert "v20.11.0 is too old" in capsys.readouterr().err


@pytest.fixture
def container(monkeypatch):
    monkeypatch.setenv("RA_IN_CONTAINER", "1")
    monkeypatch.setenv("RA_PUBLISHED_PORT", "18450")
    monkeypatch.setattr(claude_cli, "connection_state", lambda **k: ("signed_out", "not signed in"))
    config.reset_config()


def test_container_says_which_address_to_open(container):
    lines = launcher.container_lines(config.get_config(), 8484)
    text = "\n".join(lines)
    assert "open http://localhost:18450" in lines[0]
    assert "http://127.0.0.1:18450/mcp" in text and "0.0.0.0" not in text
    assert "docker compose exec -it research-assist claude" in text


def test_container_token_mode_points_to_the_token_command(container, monkeypatch, app_env):
    monkeypatch.setenv("RA_AUTH", "token")
    monkeypatch.setenv("RA_TOKEN", "s3cret-token-for-tests")
    config.reset_config()
    text = "\n".join(launcher.container_lines(config.get_config(), 8484))
    assert "research-assist token" in text and "s3cret" not in text


@pytest.mark.parametrize("in_container", [False, True])
def test_serve_never_prints_the_token(monkeypatch, capsys, in_container):
    """`serve` usually logs to a journal or `docker logs`; `research-assist token` prints the link instead."""
    import uvicorn

    monkeypatch.setenv("RA_AUTH", "token")
    monkeypatch.setenv("RA_TOKEN", "s3cret-token-for-tests")
    monkeypatch.setenv("RA_IN_CONTAINER", "1" if in_container else "0")
    announced: list[int] = []
    monkeypatch.setattr(launcher, "announce_in_container", lambda cfg, port: announced.append(port))
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    config.reset_config()
    assert main(["serve", "--port", "18451"]) == 0
    err = capsys.readouterr().err
    assert "s3cret" not in err
    assert announced == ([18451] if in_container else []) and ("research-assist token" in err) is not in_container
