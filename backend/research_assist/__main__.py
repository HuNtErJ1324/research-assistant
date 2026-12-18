"""Command line: `python -m research_assist <command>` (or the `research-assist` script).

  up [--port N] [--no-browser] [--no-build]
                            build the web app if needed, serve everything and open the browser
  serve                     run the web server (RA_HOST/RA_PORT)
  demo seed|clear           load or remove the sample library
  token [--rotate]          print the RA_AUTH=token access token and a sign-in link (--rotate: a new one)
  job <kind> [json-args]    run one job synchronously and print its result (e.g. `job alphaxiv_sync`)
  jobs                      list registered job kinds

`job` is safe while the server runs: it holds the jobs lock exclusively (jobs.exclusive_process), so it
waits for the server's running jobs to finish and the server's new jobs wait for it. The jobs it chains
run here too, before it exits.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="research-assist")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_up = sub.add_parser("up", help="build the web app if needed, run the server and open the browser")
    p_up.add_argument("--host")
    p_up.add_argument("--port", type=int)
    p_up.add_argument("--no-browser", action="store_true", help="don't open the browser")
    p_up.add_argument("--no-build", action="store_true", help="serve frontend/dist as it is")
    p_serve = sub.add_parser("serve", help="run the web server")
    p_serve.add_argument("--host")
    p_serve.add_argument("--port", type=int)
    p_job = sub.add_parser("job", help="run a job synchronously")
    p_job.add_argument("kind")
    p_job.add_argument("args", nargs="?", default="{}")
    sub.add_parser("jobs", help="list job kinds")
    p_token = sub.add_parser("token", help="print the access token (RA_AUTH=token)")
    p_token.add_argument("--rotate", action="store_true", help="replace the generated token with a new one")
    p_demo = sub.add_parser("demo", help="load or remove the sample library")
    p_demo.add_argument("action", choices=("seed", "clear"))
    ns = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)   # a line per HTTP request; jobs log their own progress
    from .config import ConfigError, get_config

    try:
        cfg = get_config()
    except ConfigError as e:
        print(f"research-assist: {e}", file=sys.stderr)
        return 2
    if ns.cmd == "up":
        from .launcher import up

        return up(cfg, host=ns.host or cfg.host, port=ns.port or cfg.port, open_browser=not ns.no_browser,
                  build=not ns.no_build)
    if ns.cmd == "serve":
        import uvicorn

        from .app import create_app

        host, port = ns.host or cfg.host, ns.port or cfg.port
        try:
            cfg.check_bind(host, port)
        except ConfigError as e:
            print(f"research-assist: {e}", file=sys.stderr)
            return 2
        if cfg.in_container:
            from .launcher import announce_in_container

            announce_in_container(cfg, port)   # the address to open on the host, once it answers
        elif cfg.auth_mode == "token":
            # Not the link itself: `serve` usually logs to a journal (`research-assist token` prints it).
            print("RA_AUTH=token: `research-assist token` prints the sign-in link", file=sys.stderr)
        uvicorn.run(create_app(), host=host, port=port, proxy_headers=False, log_level="info")
        return 0
    if ns.cmd == "token":
        return _token(cfg, rotate=ns.rotate)

    from . import db, jobs
    from .app import _register_job_modules

    db.init_db()
    _register_job_modules()
    if ns.cmd == "demo":
        return _demo(ns.action)
    if ns.cmd == "jobs":
        for k, d in sorted(jobs.registered_kinds().items()):
            print(f"{k:20} {d}")
        return 0
    if ns.cmd == "job":
        args = json.loads(ns.args)
        jobs.INLINE = True  # chained jobs run in this process, inside the exclusive lock

        def waiting() -> None:
            print("waiting for the server's running jobs to finish...", file=sys.stderr)

        with jobs.exclusive_process(on_wait=waiting):
            result = jobs.run_now(ns.kind, args, trigger="manual")
        print(json.dumps({k: result.get(k) for k in ("id", "status", "error", "result")}, indent=2, default=str))
        if result.get("log"):
            print(result["log"][-4000:], file=sys.stderr)
        return 0 if result.get("status") == "succeeded" else 1
    return 2


def browser_host(host: str) -> str:
    """The host name to put in a link to a server bound to `host`."""
    h = host.strip().strip("[]")
    return "localhost" if h in ("", "0.0.0.0", "::", "127.0.0.1", "::1") else h


def sign_in_url(host: str, port: int) -> str:
    from .auth import access_token
    from .config import get_config
    from .launcher import published_port

    cfg = get_config()
    if cfg.in_container:
        host, port = "localhost", published_port(port)   # the address on the host, not the container's
    base = cfg.public_url or f"http://{browser_host(host)}:{port}"
    return f"{base}/?token={access_token()}"


def _demo(action: str) -> int:
    from . import demo

    if action == "clear":
        r = demo.clear()
        kept = f", kept {r['kept']} that alphaXiv, Zotero or your projects also have" if r["kept"] else ""
        print(f"removed the sample library: {r['papers']} papers, {r['projects']} projects, {r['documents']} notes, "
              f"{r['briefs']} briefs{kept}")
        return 0
    try:
        counts = demo.seed()
    except demo.DemoError as e:
        print(f"research-assist: {e}", file=sys.stderr)
        return 1
    print(f"loaded the sample library: {counts['papers']} papers, {counts['projects']} projects, "
          f"{counts['documents']} notes, {counts['briefs']} briefs")
    print(_index_for_search())
    return 0


def _index_for_search() -> str:
    """Embed what has no vectors yet (the 'embed' and 'passages_embed' jobs' work), here and now, so that a
    running server's semantic search finds it without a restart. Returns what happened, for the user."""
    from . import db, embeddings, jobs, passages

    if not db.get_settings().semantic_search:
        return "semantic search is turned off in Settings, so nothing was indexed for it"

    def waiting() -> None:
        print("waiting for the server's running jobs to finish...", file=sys.stderr)

    with jobs.exclusive_process(on_wait=waiting):
        if not embeddings.available(allow_download=True):
            why = embeddings.last_error() or "the embedding model is unavailable"
            return (f"not indexed for semantic search yet ({why}); keyword search works meanwhile, and the server "
                    "indexes it when it next starts")
        n = embeddings.ensure_paper_embeddings()
        m = passages.embed_pending()
    return f"indexed it for semantic search ({n} papers, {m} passages)"


def _token(cfg, *, rotate: bool) -> int:  # noqa: ANN001
    from . import auth

    if rotate:
        if cfg.access_token:
            print("research-assist: the token comes from RA_TOKEN; change it there", file=sys.stderr)
            return 2
        auth.forget_access_token()
    token = auth.access_token()
    print(token)
    note = "" if cfg.auth_mode == "token" else " (not in use: this server runs with RA_AUTH=" + cfg.auth_mode + ")"
    print(f"sign-in link: {sign_in_url(cfg.host, cfg.port)}{note}", file=sys.stderr)
    print(f"MCP header:   Authorization: Bearer {token}", file=sys.stderr)
    if rotate:
        print("restart the server to stop accepting the old token", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
