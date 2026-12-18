"""Request checks and identity (pure ASGI middleware), in one of four modes (RA_AUTH, config.py).

Rules, in order (docs/ARCHITECTURE.md "Auth"):

* /api/health                              → always allowed
* Host check (every mode, RA_DEV_NO_AUTH    → the Host's name must be 127.0.0.1, localhost, [::1], the
  too)                                        RA_PUBLIC_URL host or, in tailscale mode, this node's tailnet
                                              name (Self.DNSName), any port (plus TestClient's "testserver"
                                              during a pytest run); else 421. Stops DNS rebinding: a page
                                              whose own name now resolves to 127.0.0.1 is "same-origin" to
                                              the browser and may even send Tailscale-User-Login, so this
                                              runs before any identity rule (a dev server on loopback can
                                              share the real data dir and secrets).
* browser cross-site checks (every mode)   → 403 for
    - unsafe methods (not GET/HEAD/OPTIONS): an Origin that isn't this Host, or Sec-Fetch-Site
      cross-site/same-site (CSRF, e.g. an auto-submitted form);
    - /api/* reads: Sec-Fetch-Dest image/script/style/iframe/… (embedding the API), or Sec-Fetch-Site
      cross-site/same-site unless it is a user-activated top-level navigation (a clicked link).
  Requests without these headers (curl, scripts, feed readers) are not affected.
* RA_DEV_NO_AUTH=1                         → allowed, Me(via="dev")
* then by mode:
  local (default)  a loopback client without forwarding headers → Me(via="local"); anything else 403
  token            the access token as `Authorization: Bearer <token>`, the `ra_token` cookie, or
                   `?token=<token>` (a page opened that way gets the cookie and is redirected to the same
                   URL without it) → Me(via="token"); otherwise 401 (browsers get a small sign-in page)
  tailscale        Tailscale-User-Login present → allowed iff it is this node's owner (owner_login()) or
                   in settings.allowed_logins (case-insensitive), Me(via="tailscale"); no identity from a
                   loopback client without forwarding headers → Me(via="local") (curl on the server);
                   anything else 403
  none             everyone → Me(via="none"). Only allowed for a loopback bind or inside the container
                   (config.check_bind), whose port compose publishes on 127.0.0.1.

Identity headers are only trusted from a loopback peer (where `tailscale serve` connects from), so a
misconfigured non-loopback bind can't be bypassed by sending the header directly. Every HTTP response
carries X-Frame-Options: DENY and CSP frame-ancestors 'none', so no other site can frame the app.
The access log never shows a `?token=` value (redact_access_log; the log may end up in journald).
"""

from __future__ import annotations

import hmac
import html
import json
import logging
import os
import re
import secrets
import subprocess
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import anyio

from . import db
from .config import get_config, read_secret, write_secret
from .models import Me

log = logging.getLogger(__name__)

HEALTH_PATH = "/api/health"
OWNER_TTL_S = 600.0         # cache `tailscale status` results for 10 minutes ...
OWNER_FAIL_TTL_S = 30.0     # ... but retry failures sooner (tailscaled may still be starting)
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}
LOCAL_HOST_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})
TEST_HOST_NAME = "testserver"   # Starlette TestClient's default Host; accepted only while pytest runs a test
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_CROSS_SITE = frozenset({"cross-site", "same-site"})
_EMBED_DESTS = frozenset({
    "image", "script", "style", "iframe", "frame", "object", "embed", "audio", "video", "track", "font",
})
SECURITY_HEADERS = ((b"x-frame-options", b"DENY"), (b"content-security-policy", b"frame-ancestors 'none'"))
_HOST_RE = re.compile(r"(?:\[(?P<v6>[0-9a-f:.]+)\]|(?P<name>[a-z0-9._-]+))(?::\d{1,5})?")

TOKEN_COOKIE = "ra_token"
TOKEN_SECRET_KEY = "access_token"
TOKEN_COOKIE_MAX_AGE = 400 * 24 * 3600    # browsers cap cookie lifetimes at 400 days
LOGIN_PATH = "/auth/login"
LOGOUT_PATH = "/auth/logout"
TOKEN_FLOW = object()   # _identify: no valid token yet, but a sign-in step (form, ?token=, sign-out) applies
_token_lock = threading.Lock()
_token_cache: dict[str, str] = {}   # secrets file -> generated token (read once per process)

_node_lock = threading.Lock()
_node_cache: tuple[float, str | None, str | None] | None = None   # (expires_at monotonic, login, DNS name)


def _host_name(value: str | None) -> str | None:
    """Lower-case host name of a Host header / URL netloc, without port or trailing dot; None if malformed."""
    m = _HOST_RE.fullmatch((value or "").strip().lower())
    if m is None:
        return None
    return (m["v6"] or m["name"]).rstrip(".") or None


def _node_info() -> tuple[str | None, str | None]:
    """(owner LoginName, Self.DNSName) from `tailscale status --json` (cached); None for what can't be read."""
    global _node_cache
    with _node_lock:
        now = time.monotonic()
        if _node_cache is not None and now < _node_cache[0]:
            return _node_cache[1], _node_cache[2]
        login: str | None = None
        dns_name: str | None = None
        try:
            proc = subprocess.run(
                [get_config().tailscale_bin, "status", "--json"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=5, check=False,
            )
            data = json.loads(proc.stdout)
            node = data["Self"]
            dns = node.get("DNSName")
            dns_name = _host_name(dns) if isinstance(dns, str) else None
            name = data["User"][str(node["UserID"])]["LoginName"]
            login = name.strip() if isinstance(name, str) and name.strip() else None
        except Exception as e:  # noqa: BLE001 - any failure means "unknown"
            log.warning("could not read this node's tailnet owner via `tailscale status`: %s", type(e).__name__)
        _node_cache = (now + (OWNER_TTL_S if login else OWNER_FAIL_TTL_S), login, dns_name)
        return login, dns_name


def owner_login() -> str | None:
    """LoginName of this node's owner from `tailscale status --json` (cached); None on any failure."""
    return _node_info()[0]


def node_dns_name() -> str | None:
    """This node's tailnet name (Self.DNSName, lower case, no trailing dot; cached); None on any failure."""
    return _node_info()[1]


def reset_owner_cache() -> None:
    """Forget the cached `tailscale status` (owner login and DNS name)."""
    global _node_cache
    with _node_lock:
        _node_cache = None


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    h = host.lower()
    return h in _LOOPBACK or h.startswith("127.") or h == "::ffff:127.0.0.1"


def _has_proxy_headers(headers: dict[str, str]) -> bool:
    return any(
        k in ("forwarded", "x-real-ip") or k.startswith(("x-forwarded-", "tailscale-")) for k in headers
    )


def access_token() -> str:
    """The RA_AUTH=token access token: RA_TOKEN, else the one in the secrets file (generated on first use)."""
    cfg = get_config()
    if cfg.access_token:
        return cfg.access_token
    key = str(cfg.secrets_path)
    with _token_lock:
        token = _token_cache.get(key) or read_secret(TOKEN_SECRET_KEY)
        if not token:
            token = secrets.token_urlsafe(24)
            write_secret(TOKEN_SECRET_KEY, token)
        _token_cache[key] = token
        return token


def forget_access_token() -> None:
    """Drop the generated token (a new one is made on next use); a running server keeps the old one until it
    restarts."""
    with _token_lock:
        _token_cache.pop(str(get_config().secrets_path), None)
        write_secret(TOKEN_SECRET_KEY, None)


def _token_ok(candidate: str | None) -> bool:
    return bool(candidate) and hmac.compare_digest(candidate.strip().encode(), access_token().encode())


def _cookies(headers: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in headers.get("cookie", "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name and name not in out:
            out[name] = value.strip().strip('"')
    return out


def _bearer(headers: dict[str, str]) -> str | None:
    scheme, _, value = headers.get("authorization", "").partition(" ")
    return value.strip() or None if scheme.lower() == "bearer" else None


_TOKEN_IN_QUERY = re.compile(r"([?&]token=)[^&#\s]*")


class RedactTokenFilter(logging.Filter):
    """Masks the value of `?token=` in log records (uvicorn's access log shows every request's query)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and any(isinstance(a, str) and "token=" in a for a in record.args):
            record.args = tuple(_TOKEN_IN_QUERY.sub(r"\1[redacted]", a) if isinstance(a, str) else a
                                for a in record.args)
        return True


def redact_access_log() -> None:
    """Keep access tokens out of uvicorn's access log (sign-in links and feed URLs carry them). Idempotent."""
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, RedactTokenFilter) for f in logger.filters):
        logger.addFilter(RedactTokenFilter())


def _query_token(scope: dict[str, Any]) -> str | None:
    query = (scope.get("query_string") or b"").decode("latin-1")
    for k, v in parse_qsl(query, keep_blank_values=True):
        if k == "token":
            return v
    return None


def _token_cookie_header(scope: dict[str, Any], value: str, max_age: int) -> tuple[bytes, bytes]:
    secure = "; Secure" if scope.get("scheme") in ("https", "wss") else ""
    return (b"set-cookie",
            f"{TOKEN_COOKIE}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict{secure}".encode())


def _is_machine_path(path: str) -> bool:
    """The API, MCP and the feed: scripts, agents and feed readers, never a page to sign in on."""
    return path in ("/api", "/mcp") or path.startswith(("/api/", "/mcp/", "/feed/"))


def _wants_html(scope: dict[str, Any], headers: dict[str, str]) -> bool:
    path = scope.get("path") or ""
    if _is_machine_path(path):
        return False
    return str(scope.get("method") or "GET").upper() in ("GET", "HEAD") and "text/html" in headers.get("accept", "")


def _known_host_names() -> set[str]:
    """Host names this server answers to without asking tailscale: loopback names + RA_PUBLIC_URL's host
    (+ "testserver" while pytest is running a test, so TestClient's default works in the test suite)."""
    names = set(LOCAL_HOST_NAMES)
    public = get_config().public_url
    if public and (name := _host_name(urlsplit(public).netloc)):
        names.add(name)
    if os.environ.get("PYTEST_CURRENT_TEST"):
        names.add(TEST_HOST_NAME)
    return names


async def _host_allowed(raw_host: str | None) -> bool:
    """Whether the Host header names this server. Only the name counts: the port is the one the browser
    connected to (8484 behind `tailscale serve`, another for `serve --port` or the Vite dev proxy), and a
    rebinding page can't pick a name it doesn't control, whatever the port. Only tailscale mode asks
    `tailscale status` for this node's name."""
    name = _host_name(raw_host)
    if name is None:
        return False
    if name in _known_host_names():
        return True
    if get_config().auth_mode != "tailscale":
        return False
    return name == await anyio.to_thread.run_sync(node_dns_name)


def _origin_matches_host(origin: str, host: str | None) -> bool:
    netloc = urlsplit(origin.strip()).netloc.lower()   # "null" (sandboxed/opaque origins) → ""
    return bool(netloc) and netloc == (host or "").strip().lower()


def _cross_site_denial(scope: dict[str, Any], headers: dict[str, str]) -> str | None:
    """Why a browser request from another site is refused (CSRF / embedding the API), or None."""
    site = headers.get("sec-fetch-site", "").lower()
    method = str(scope.get("method") or "GET").upper()
    if scope["type"] == "websocket" or method not in SAFE_METHODS:
        origin = headers.get("origin")
        if origin is not None and not _origin_matches_host(origin, headers.get("host")):
            return "cross-origin request refused: its Origin is not this site"
        if site in _CROSS_SITE:
            return "cross-site request refused"
        return None
    path = scope.get("path") or ""
    if path != "/api" and not path.startswith("/api/"):
        return None
    dest = headers.get("sec-fetch-dest", "").lower()
    if dest in _EMBED_DESTS:
        return f"the API can't be loaded as a subresource ({dest})"
    clicked = (
        headers.get("sec-fetch-mode", "").lower() == "navigate"
        and dest == "document"
        and headers.get("sec-fetch-user") == "?1"
    )
    if site in _CROSS_SITE and not clicked:
        return "cross-site request to the API refused"
    return None


def _check_tailscale(login: str, headers: dict[str, str]) -> Me | None:
    """Me for an allowed Tailscale login, else None (runs in a worker thread: DB + subprocess).

    This node's owner is always allowed; settings.allowed_logins adds other logins (so a list that
    leaves the owner out can't lock them out)."""
    wanted = login.lower()
    allowed = {a.strip().lower() for a in db.get_settings().allowed_logins if a and a.strip()}
    if wanted not in allowed and wanted != (owner_login() or "").strip().lower():
        return None
    return Me(
        login=login,
        name=headers.get("tailscale-user-name") or None,
        profile_pic=headers.get("tailscale-user-profile-pic") or None,
        via="tailscale",
        auth="tailscale",
    )


def _with_security_headers(send: Any) -> Any:
    async def wrapped(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            headers = list(message.get("headers") or [])
            present = {bytes(k).lower() for k, _ in headers}
            headers += [(k, v) for k, v in SECURITY_HEADERS if k not in present]
            message = {**message, "headers": headers}
        await send(message)

    return wrapped


LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Research Assist — sign in</title>
<style>
  body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#191724;color:#e0def4;
       font:15px/1.5 system-ui,sans-serif}}
  form{{background:#1f1d2e;border:1px solid #26233a;border-radius:10px;padding:28px;width:min(360px,90vw)}}
  h1{{font-size:18px;margin:0 0 6px}} p{{color:#908caa;margin:0 0 16px;font-size:13px}}
  input{{box-sizing:border-box;width:100%;padding:9px 10px;border-radius:6px;border:1px solid #403d52;
        background:#191724;color:#e0def4;font:inherit}}
  button{{margin-top:12px;width:100%;padding:9px;border:0;border-radius:6px;background:#c4a7e7;color:#191724;
         font:inherit;font-weight:600;cursor:pointer}}
  .err{{color:#eb6f92}}
</style></head>
<body><form method="post" action="{action}">
  <h1>Research Assist</h1>
  <p>This server asks for its access token (RA_AUTH=token). Run <code>research-assist token</code> on the
     server to see it.</p>
  {error}
  <input type="password" name="token" autocomplete="current-password" placeholder="Access token" autofocus required>
  <input type="hidden" name="next" value="{next}">
  <button type="submit">Sign in</button>
</form></body></html>
"""


def _safe_next(value: str | None) -> str:
    """A same-site path to go to after signing in (never another origin)."""
    v = (value or "/").strip()
    return v if v.startswith("/") and not v.startswith(("//", "/\\")) else "/"


def _without_token(scope: dict[str, Any]) -> str:
    query = [(k, v) for k, v in parse_qsl((scope.get("query_string") or b"").decode("latin-1"),
                                          keep_blank_values=True) if k != "token"]
    return _safe_next((scope.get("path") or "/") + (f"?{urlencode(query)}" if query else ""))


class AuthMiddleware:
    """Pure ASGI middleware; sets scope["state"]["identity"] (request.state.identity) to a models.Me."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http":
            send = _with_security_headers(send)
        identity, denial = await self._identify(scope)
        if denial is not None:
            await self._forbid(scope, receive, send, *denial)
            return
        if identity is TOKEN_FLOW:
            if scope["type"] == "http":
                await self._token_flow(scope, receive, send)
            else:
                await self._forbid(scope, receive, send, 401, "access token required")
            return
        if isinstance(identity, Me):
            scope.setdefault("state", {})["identity"] = identity
        await self.app(scope, receive, send)

    async def _identify(self, scope: dict[str, Any]) -> tuple[Me | object | None, tuple[int, str] | None]:
        """(identity, None) to let the request through (identity None for /api/health), (None, (status,
        detail)) to refuse it, or (TOKEN_FLOW, None) for the token sign-in flow (_token_flow)."""
        cfg = get_config()
        dev = cfg.dev_no_auth
        mode = cfg.auth_mode
        if scope.get("path") == HEALTH_PATH:
            return (Me(login=None, via="dev", auth=mode) if dev else None), None
        headers: dict[str, str] = {}
        for k, v in scope.get("headers") or []:
            headers.setdefault(k.decode("latin-1").lower(), v.decode("latin-1").strip())
        # Host first, dev mode included: a DNS-rebound page reaches us from loopback and can forge
        # Tailscale-User-Login, and a dev server admits every loopback client.
        if not await _host_allowed(headers.get("host")):
            host = (headers.get("host") or "")[:100]
            names = "localhost, 127.0.0.1" + (", its tailnet name" if mode == "tailscale" else "")
            return None, (421, f"this server does not answer to Host {host!r}: use {names}, or set RA_PUBLIC_URL")
        if (why := _cross_site_denial(scope, headers)) is not None:
            return None, (403, why)
        if dev:
            return Me(login=None, via="dev", auth=mode), None
        if mode == "none":
            return Me(login=None, via="none", auth=mode), None
        client = scope.get("client")
        loopback = _is_loopback(client[0] if client else None)
        direct_local = loopback and not _has_proxy_headers(headers)
        if mode == "token":
            path = scope.get("path") or ""
            query = _query_token(scope)
            query_ok = query is not None and _token_ok(query)
            if path in (LOGIN_PATH, LOGOUT_PATH) or (query_ok and not _is_machine_path(path)):
                return TOKEN_FLOW, None     # sign in / out, or a ?token= link: cookie + clean redirect
            if query_ok or _token_ok(_bearer(headers) or _cookies(headers).get(TOKEN_COOKIE)):
                return Me(login=None, via="token", auth=mode), None
            if _wants_html(scope, headers):
                return TOKEN_FLOW, None
            return None, (401, "this server needs its access token (RA_AUTH=token): send `Authorization: Bearer "
                               "<token>`; `research-assist token` on the server prints it")
        if mode == "local":
            if direct_local:
                return Me(login=None, via="local", auth=mode), None
            return None, (403, "this server only accepts requests from its own machine (RA_AUTH=local); "
                               "use RA_AUTH=token or RA_AUTH=tailscale to reach it from other devices")
        # tailscale
        login = headers.get("tailscale-user-login")
        if login is not None:
            if not loopback:
                return None, (403, "Tailscale identity headers are only accepted via tailscale serve")
            if not login:
                return None, (403, "empty Tailscale login")
            me = await anyio.to_thread.run_sync(_check_tailscale, login, headers)
            if me is None:
                why = f"{login} is not allowed to use this Research Assist (see Settings → allowed logins)"
                return None, (403, why)
            return me, None
        if direct_local:
            return Me(login=None, via="local", auth=mode), None
        return None, (403, "a Tailscale user identity is required (tagged devices and proxies without one are refused)")

    async def _token_flow(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        """Token mode without a valid credential: ?token= (cookie + redirect), the sign-in form, sign-out."""
        path = scope.get("path") or ""
        method = str(scope.get("method") or "GET").upper()
        if path == LOGOUT_PATH:
            await self._redirect(send, "/", _token_cookie_header(scope, "", 0))
            return
        if path == LOGIN_PATH and method == "POST":
            form = await self._read_form(receive)
            if _token_ok(form.get("token")):
                cookie = _token_cookie_header(scope, access_token(), TOKEN_COOKIE_MAX_AGE)
                await self._redirect(send, _safe_next(form.get("next")), cookie)
                return
            await self._login_page(send, _safe_next(form.get("next")), "That token is not right.", 401)
            return
        query = _query_token(scope)
        if query is not None and _token_ok(query):
            cookie = _token_cookie_header(scope, access_token(), TOKEN_COOKIE_MAX_AGE)
            await self._redirect(send, _without_token(scope), cookie)
            return
        if path == LOGIN_PATH:
            query = dict(parse_qsl((scope.get("query_string") or b"").decode("latin-1")))
            await self._login_page(send, _safe_next(query.get("next")), "", 401)
            return
        await self._login_page(send, _without_token(scope), "", 401)

    @staticmethod
    async def _read_form(receive: Any) -> dict[str, str]:
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if len(body) > 16_384 or not message.get("more_body"):
                break
        return dict(parse_qsl(body[:16_384].decode("utf-8", "replace"), keep_blank_values=True))

    @staticmethod
    async def _redirect(send: Any, location: str, *extra: tuple[bytes, bytes]) -> None:
        await send({
            "type": "http.response.start",
            "status": 303,
            "headers": [(b"location", location.encode("latin-1", "replace")), (b"content-length", b"0"),
                        (b"cache-control", b"no-store"), *extra],
        })
        await send({"type": "http.response.body", "body": b""})

    @staticmethod
    async def _login_page(send: Any, next_path: str, error: str, status: int) -> None:
        body = LOGIN_PAGE.format(
            action=LOGIN_PATH, next=html.escape(next_path, quote=True),
            error=f'<p class="err">{html.escape(error)}</p>' if error else "",
        ).encode()
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"text/html; charset=utf-8"), (b"content-length", str(len(body)).encode()),
                        (b"cache-control", b"no-store")],
        })
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    async def _forbid(scope: dict[str, Any], receive: Any, send: Any, status: int, detail: str) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = json.dumps({"detail": detail}).encode()
        headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
        if status == 401:
            headers.append((b"www-authenticate", b'Bearer realm="research-assist"'))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})


# The name it had while Tailscale was the only mode.
TailscaleAuthMiddleware = AuthMiddleware
