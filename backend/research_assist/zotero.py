"""Zotero sync (docs/PROJECTS.md "Zotero sync"): Web API v3 client, jobs 'zotero_sync' and 'zotero_push'.

* Connection: the user pastes an API key; ``GET /keys/<key>`` gives userID / username / access. The key
  lives in the secrets file (``config.write_secret('zotero_api_key')``), everything else in
  ``db.set_kv('zotero', {...})``: user_id, username, can_write, default_status, library_version,
  last_error, auth_error. The key is never logged or returned (httpx's request log is redacted too).
* Pull ('zotero_sync'), following Zotero's sync recipe: list the keys of collections and top-level items
  changed since the stored library version (``format=versions``), then fetch those objects by key, 50
  per request (``include=data,bibtex``). Fetching by key, not by offset, means an item deleted while a
  long sync runs cannot shift another item out of the listing; the new library version is the oldest
  listing's, so anything changed during the pass is fetched again next time. Items become papers
  (arXiv id > DOI > ``zotero:<key>``), merged into existing rows without touching user fields; Better
  BibTeX keys become cite keys (replacing keys the app generated, and following later changes of the
  item's key; a second item of the same paper does not take over the first one's key, see
  ``zotero_items.cite_key``); Zotero's BibTeX is stored for non-arXiv items. Items in a project's linked
  collection become ``cite`` papers of that project (direct SQL, so nothing is pushed back). Items
  deleted or moved to the trash in Zotero (``/deleted``, the trash listing, or, on a full sync, missing
  from the listing) leave their collections like any removed item, so linked projects stop citing them,
  and lose their mapping; papers stay. Batches are committed one transaction each.
  Child items (attachments, notes, PDF annotations; docs/SOURCES.md) are listed separately with their own
  ``children_version``: notes and annotations on a paper become paper_annotations, standalone notes become
  documents (kind zotero_note), attachments are recorded for the full-text job's PDFs.
* Push ('zotero_push'): processes ``zotero_outbox`` (add/remove a paper's item to/from a project's
  collection, create a collection). Items are never deleted. Only runs with a write-enabled key. An
  item the push finds deleted or trashed is dropped the same way a pull drops it.

Both jobs hold one lock so a push never lands between a pull's fetch and its merge.
Tests mock HTTP with respx and replace ``_sleep``.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Self
from urllib.parse import quote

import httpx

from . import annotations, arxiv, bibtex, config, db, documents, jobs, papers, passages
from .models import ZoteroCollection, ZoteroStatus

log = logging.getLogger(__name__)

API_BASE = "https://api.zotero.org"
API_VERSION = "3"
SECRET_KEY = "zotero_api_key"
STATE_KEY = "zotero"
ORIGIN = "zotero_sync"
TIMEOUT = httpx.Timeout(60.0, connect=15.0)
PAGE_SIZE = 100               # objects per page of a paged listing
KEY_BATCH = 50                # objects fetched per request by key (the API's maximum)
MAX_RETRIES = 4              # retries after the first attempt (429 / 5xx / network errors)
MAX_WAIT_S = 300.0            # refuse to sleep longer than this for one Retry-After / Backoff
MAX_ATTEMPTS = 5              # outbox op attempts before it is marked failed
OP_BATCH = 50
SKIP_TYPES = frozenset({"attachment", "note", "annotation"})
TO_READ_TAGS = frozenset({"to-read", "toread", "unread", "to read"})
DONE_TAGS = frozenset({"read", "done"})

_sleep = time.sleep           # test seam
_lock = threading.RLock()     # shared by pull and push (re-entrant: inline jobs may nest)
_backoff_lock = threading.Lock()
_not_before = 0.0             # time.monotonic() before which no request may be sent (Backoff header)


class ZoteroError(RuntimeError):
    """Zotero could not be reached or refused a request (message is safe to show; never has the key)."""


class ZoteroAuthError(ZoteroError):
    """The API key was rejected (revoked) or lacks the permission the request needs."""


class ZoteroNotFound(ZoteroError):
    pass


class ZoteroPreconditionFailed(ZoteroError):
    """HTTP 412: the object changed since the given version, or the write token was already used."""


class ZoteroLinkError(ValueError):
    """A project <-> collection link request that cannot be honoured (message is user-facing)."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


# ------------------------------------------------------------------------------------------------
# Keep the key out of httpx's INFO request log ("HTTP Request: GET https://api.zotero.org/keys/<key>")
# ------------------------------------------------------------------------------------------------
_KEY_URL = re.compile(r"(api\.zotero\.org/keys/)[^/\s?\"']+")


class _RedactKeyFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if record.args and isinstance(record.args, tuple):
                record.args = tuple(
                    _KEY_URL.sub(r"\1<redacted>", str(a)) if "api.zotero.org/keys/" in str(a) else a
                    for a in record.args
                )
            if isinstance(record.msg, str) and "api.zotero.org/keys/" in record.msg:
                record.msg = _KEY_URL.sub(r"\1<redacted>", record.msg)
        except Exception:  # noqa: BLE001, S110 - logging must never fail
            pass
        return True


if not any(isinstance(f, _RedactKeyFilter) for f in logging.getLogger("httpx").filters):
    logging.getLogger("httpx").addFilter(_RedactKeyFilter())


# ------------------------------------------------------------------------------------------------
# HTTP client
# ------------------------------------------------------------------------------------------------
def _wait_for_backoff() -> None:
    with _backoff_lock:
        wait = _not_before - time.monotonic()
    if wait > 0:
        _sleep(wait)


def _note_backoff(seconds: float) -> None:
    global _not_before
    with _backoff_lock:
        _not_before = max(_not_before, time.monotonic() + seconds)


def _header_seconds(r: httpx.Response, name: str) -> float | None:
    raw = (r.headers.get(name) or "").strip()
    try:
        return max(0.0, float(raw)) if raw else None
    except ValueError:
        return None


def _version(r: httpx.Response) -> int | None:
    raw = r.headers.get("Last-Modified-Version")
    return int(raw) if raw and raw.strip().isdigit() else None


class Client:
    """Minimal Zotero Web API v3 client for one user library. Use as a context manager."""

    def __init__(self, api_key: str, user_id: int | None = None, *, http: httpx.Client | None = None):
        self._key = api_key
        self.user_id = user_id
        self._http = http or httpx.Client(
            timeout=TIMEOUT,
            headers={"User-Agent": "research-assist/0.1 (self-hosted)"},
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _safe(self, text: str) -> str:
        return text.replace(self._key, "<key>") if self._key else text

    def _lib(self, path: str) -> str:
        if self.user_id is None:
            raise ZoteroError("Zotero user id unknown; connect Zotero again")
        return f"/users/{self.user_id}{path}"

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Send a request with retries for 429 / 5xx / network errors, honouring Backoff and Retry-After."""
        h = {"Zotero-API-Version": API_VERSION, "Zotero-API-Key": self._key, **(headers or {})}
        shown = self._safe(f"{method} {path}")
        for attempt in range(MAX_RETRIES + 1):
            _wait_for_backoff()
            try:
                r = self._http.request(method, API_BASE + path, params=params, json=json_body, headers=h)
            except httpx.TransportError as e:
                if attempt == MAX_RETRIES:
                    raise ZoteroError(f"could not reach Zotero ({type(e).__name__}) for {shown}") from None
                wait = 2.0 * 2 ** attempt
                log.warning("Zotero %s failed (%s); retrying in %.0f s", shown, type(e).__name__, wait)
                _sleep(wait)
                continue
            backoff = _header_seconds(r, "Backoff")
            if backoff:  # server under load: pause before the next request (this response is still valid)
                _note_backoff(min(backoff, MAX_WAIT_S))
            code = r.status_code
            if code in (429, 500, 502, 503, 504):
                if attempt == MAX_RETRIES:
                    raise ZoteroError(f"Zotero returned HTTP {code} for {shown} after {attempt + 1} attempts")
                wait = _header_seconds(r, "Retry-After")
                wait = wait if wait is not None else 2.0 * 2 ** attempt
                if wait > MAX_WAIT_S:
                    raise ZoteroError(f"Zotero is rate limiting (HTTP {code}, retry after {wait:.0f} s); try later")
                log.warning("Zotero %s → HTTP %s; retrying in %.0f s", shown, code, wait)
                _sleep(wait)
                continue
            if code < 400:
                return r
            detail = self._safe(" ".join(r.text.split())[:200]) if r.text else ""
            msg = f"Zotero returned HTTP {code} for {shown}" + (f": {detail}" if detail else "")
            if code in (401, 403):
                raise ZoteroAuthError(msg)
            if code == 404:
                raise ZoteroNotFound(msg)
            if code == 412:
                raise ZoteroPreconditionFailed(msg)
            raise ZoteroError(msg)
        raise AssertionError("unreachable")  # pragma: no cover

    def _json(self, r: httpx.Response) -> Any:
        try:
            return r.json()
        except ValueError:
            raise ZoteroError(f"Zotero sent an unreadable response (HTTP {r.status_code})") from None

    # --- reads -----------------------------------------------------------------------------------
    def key_info(self) -> dict[str, Any]:
        """GET /keys/<key>: {userID, username, access}. ZoteroAuthError if Zotero doesn't know the key."""
        try:
            r = self.request("GET", f"/keys/{self._key}")
        except ZoteroNotFound:
            raise ZoteroAuthError("Zotero doesn't recognise this API key (it may have been deleted)") from None
        data = self._json(r)
        if not isinstance(data, dict) or not data.get("userID"):
            raise ZoteroError("unexpected answer from Zotero's key endpoint")
        return data

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> tuple[Any, int | None]:
        r = self.request("GET", self._lib(path), params=params)
        return self._json(r), _version(r)

    def versions(self, path: str, params: dict[str, Any] | None = None) -> tuple[dict[str, int], int | None]:
        """``format=versions`` listing of `path`: ({object key: version}, the library version it reflects).

        Zotero answers with every key at once. Should it ever page the answer (Total-Results larger than
        what came back), the rest is fetched too, and the listing starts over when the library changed
        between pages, so no key is skipped.
        """
        for _attempt in range(3):
            out: dict[str, int] = {}
            first: int | None = None
            start = 0
            while True:
                q = {**(params or {}), "format": "versions"}
                if start:
                    q.update(start=start, limit=PAGE_SIZE)
                r = self.request("GET", self._lib(path), params=q)
                data = self._json(r)
                if not isinstance(data, dict):
                    raise ZoteroError(f"unexpected answer from Zotero for {path}")
                if start == 0:
                    first = _version(r)
                elif _version(r) != first:
                    break  # the library changed between pages: list again
                out.update({str(k): v if isinstance(v, int) else 0 for k, v in data.items()})
                start += len(data)
                raw_total = r.headers.get("Total-Results", "").strip()
                if not data or not raw_total.isdigit() or start >= int(raw_total):
                    return out, first
        raise ZoteroError(f"the Zotero library kept changing while listing {path}; the next sync retries")

    def by_keys(
        self, path: str, key_param: str, keys: list[str], params: dict[str, Any] | None = None,
    ) -> Iterator[list[Any]]:
        """Yield the objects with these keys, KEY_BATCH per request (keys deleted since are just missing)."""
        for i in range(0, len(keys), KEY_BATCH):
            chunk = keys[i:i + KEY_BATCH]
            r = self.request(
                "GET", self._lib(path), params={**(params or {}), key_param: ",".join(chunk), "limit": len(chunk)},
            )
            batch = self._json(r)
            if not isinstance(batch, list):
                raise ZoteroError(f"unexpected answer from Zotero for {path}")
            yield batch

    def get_item(self, item_key: str) -> dict[str, Any]:
        data, _ = self.get_json(f"/items/{item_key}")
        if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
            raise ZoteroError(f"unexpected answer from Zotero for item {item_key}")
        return data

    def download_file(self, item_key: str, *, max_bytes: int = 100 * 2**20) -> bytes:
        """GET /items/<key>/file: an attachment's stored file (fulltext.py's Zotero PDFs).

        Zotero redirects to its file storage; that request goes without the API key header, so the key
        never leaves api.zotero.org. ZoteroNotFound when Zotero stores no file for the item.
        """
        r = self.request("GET", self._lib(f"/items/{item_key}/file"))
        if not r.is_redirect:
            if len(r.content) > max_bytes:
                raise ZoteroError(f"attachment {item_key} is larger than {max_bytes // 2**20} MB")
            return r.content
        location = r.headers.get("Location")
        if not location:
            raise ZoteroError(f"Zotero sent a redirect without a location for attachment {item_key}")
        try:
            with self._http.stream("GET", r.url.join(location), follow_redirects=True) as s:
                if s.status_code != 200:
                    raise ZoteroError(f"Zotero file storage returned HTTP {s.status_code} for attachment {item_key}")
                body = bytearray()
                for part in s.iter_bytes():
                    body += part
                    if len(body) > max_bytes:
                        raise ZoteroError(f"attachment {item_key} is larger than {max_bytes // 2**20} MB")
                return bytes(body)
        except httpx.HTTPError as e:
            raise ZoteroError(f"could not download attachment {item_key} ({type(e).__name__})") from None

    # --- writes ----------------------------------------------------------------------------------
    def patch_item(self, item_key: str, patch: dict[str, Any], version: int) -> int | None:
        """PATCH an item if unmodified since `version`; returns the new item version (412 → raises)."""
        r = self.request(
            "PATCH", self._lib(f"/items/{item_key}"), json_body=patch,
            headers={"If-Unmodified-Since-Version": str(version)},
        )
        return _version(r)

    def create(self, kind: str, obj: dict[str, Any], write_token: str) -> dict[str, Any]:
        """POST one item / collection; returns the created object JSON ({key, version, data, ...})."""
        r = self.request(
            "POST", self._lib(f"/{kind}"), json_body=[obj], headers={"Zotero-Write-Token": write_token},
        )
        res = self._json(r)
        if not isinstance(res, dict):
            raise ZoteroError(f"unexpected answer from Zotero when creating {kind}")
        failed = (res.get("failed") or {}).get("0")
        if failed:
            raise ZoteroError(
                f"Zotero refused the new {kind[:-1]}: {failed.get('message') or 'unknown error'} "
                f"(code {failed.get('code')})"
            )
        made = (res.get("successful") or {}).get("0")
        if isinstance(made, dict) and made.get("key"):
            if not made.get("version"):
                made["version"] = _version(r) or 0
            return made
        key = (res.get("success") or {}).get("0")
        if key:
            return {"key": key, "version": _version(r) or 0, "data": obj}
        raise ZoteroError(f"Zotero did not confirm the new {kind[:-1]}")


# ------------------------------------------------------------------------------------------------
# Connection state
# ------------------------------------------------------------------------------------------------
def _state() -> dict[str, Any]:
    s = db.get_kv(STATE_KEY)
    return s if isinstance(s, dict) else {}


def _update_state(**changes: Any) -> dict[str, Any]:
    s = {**_state(), **changes}
    db.set_kv(STATE_KEY, s)
    return s


def _api_key() -> str | None:
    return config.read_secret(SECRET_KEY) or None


def is_connected() -> bool:
    """A key is stored, its user is known and Zotero hasn't rejected it since (cheap; never raises)."""
    try:
        s = _state()
        return bool(_api_key() and s.get("user_id") and not s.get("auth_error"))
    except Exception:  # noqa: BLE001 - status probes must never fail
        return False


def can_write() -> bool:
    try:
        return is_connected() and bool(_state().get("can_write"))
    except Exception:  # noqa: BLE001
        return False


def _client() -> Client:
    key = _api_key()
    uid = _state().get("user_id")
    if not key or not uid:
        raise ZoteroError("Zotero is not connected; add an API key in Settings → Zotero")
    return Client(key, int(uid))


def _mark_auth_error(message: str) -> None:
    """Zotero rejected the key: show as disconnected (key kept so a manual sync can re-validate)."""
    _update_state(auth_error=True, last_error=message, error_at=db.now_iso())
    log.warning("Zotero: %s", message)


def _access(info: dict[str, Any]) -> tuple[bool, bool]:
    user = (info.get("access") or {}).get("user") or {}
    return bool(user.get("library")), bool(user.get("write"))


def _count(sql: str, params: tuple[Any, ...] = ()) -> int:
    return int(db.conn().execute(sql, params).fetchone()[0])


def get_status() -> ZoteroStatus:
    s = _state()
    last = jobs.last_job("zotero_sync")
    last_ok = jobs.last_job("zotero_sync", status="succeeded")
    error = s.get("last_error")
    if not error and s and last and last.get("status") == "failed":
        error = last.get("error")
    uid = s.get("user_id")
    return ZoteroStatus(
        connected=is_connected(),
        username=s.get("username"),
        user_id=int(uid) if uid else None,
        can_write=bool(s.get("can_write")),
        default_status=s.get("default_status") or "to_read",
        last_sync_at=(last_ok or {}).get("finished_at"),
        last_sync_status=(last or {}).get("status"),
        last_error=error,
        item_count=_count("SELECT count(*) FROM zotero_items"),
        collection_count=_count("SELECT count(*) FROM zotero_collections"),
        pending_push=_count("SELECT count(*) FROM zotero_outbox WHERE status = 'pending'"),
        failed_push=_count("SELECT count(*) FROM zotero_outbox WHERE status = 'failed'"),
    )


def _clear_mirror(c: sqlite3.Connection) -> None:
    c.execute("DELETE FROM zotero_outbox")
    c.execute("DELETE FROM zotero_items")
    c.execute("DELETE FROM zotero_collections")
    c.execute("UPDATE projects SET zotero_collection_key = NULL WHERE zotero_collection_key IS NOT NULL")


def connect(api_key: str, default_status: str = "to_read") -> ZoteroStatus:
    """Validate the key with Zotero and store the connection. Raises ZoteroError (message user-facing).

    Connecting a different Zotero account drops the previous account's mirror and project links.
    """
    key = api_key.strip()
    if not re.fullmatch(r"[A-Za-z0-9]{10,100}", key):
        raise ZoteroAuthError("that doesn't look like a Zotero API key (letters and digits, from zotero.org/settings/keys)")
    with Client(key) as client:
        try:
            info = client.key_info()
        except ZoteroAuthError:
            raise ZoteroAuthError(
                "Zotero doesn't accept this API key; copy it again from zotero.org/settings/keys"
            ) from None
    library, write = _access(info)
    if not library:
        raise ZoteroAuthError(
            "this key can't read your personal library; edit it at zotero.org/settings/keys and tick "
            "'Allow library access'"
        )
    uid = int(info["userID"])
    prev = _state()
    same_user = prev.get("user_id") == uid
    config.write_secret(SECRET_KEY, key)  # a running sync/push of another key notices and stops
    got = _lock.acquire(timeout=30)
    try:
        with db.transaction() as c:
            if not same_user:
                _clear_mirror(c)
            elif write:  # write access (back): retry pushes that failed
                c.execute(
                    "UPDATE zotero_outbox SET status = 'pending', attempts = 0, updated_at = ? WHERE status = 'failed'",
                    (db.now_iso(),),
                )
            db.set_kv(STATE_KEY, {
                "user_id": uid,
                "username": info.get("username") or None,
                "can_write": write,
                "default_status": default_status,
                "library_version": prev.get("library_version") if same_user else None,
                "connected_at": db.now_iso(),
                "last_error": None,
                "auth_error": False,
            })
    finally:
        if got:
            _lock.release()
    try:
        jobs.submit("zotero_sync", trigger="manual")
    except Exception as e:  # noqa: BLE001 - the connection is stored; the scheduler syncs later
        log.warning("could not submit zotero_sync: %s", e)
    return get_status()


def disconnect() -> ZoteroStatus:
    """Forget the key, state and mirror (papers stay; projects are unlinked)."""
    config.write_secret(SECRET_KEY, None)  # a running sync/push notices and stops at its next step
    got = _lock.acquire(timeout=30)
    try:
        with db.transaction() as c:
            _clear_mirror(c)
            db.set_kv(STATE_KEY, None)
    finally:
        if got:
            _lock.release()
    return get_status()


def list_collections() -> list[ZoteroCollection]:
    """Mirrored collections ordered by path ("Parent / Child"), with the project linked to each."""
    rows = db.conn().execute(
        "SELECT zc.key, zc.name, zc.parent_key, zc.item_count, "
        "(SELECT p.id FROM projects p WHERE p.zotero_collection_key = zc.key ORDER BY p.id LIMIT 1) AS project_id "
        "FROM zotero_collections zc"
    ).fetchall()
    by_key = {r["key"]: r for r in rows}

    def path(r: sqlite3.Row) -> str:
        parts, seen, cur = [], set(), r
        while cur is not None and cur["key"] not in seen:
            seen.add(cur["key"])
            parts.append(cur["name"].casefold())
            cur = by_key.get(cur["parent_key"]) if cur["parent_key"] else None
        return "\x00".join(reversed(parts))

    return [
        ZoteroCollection(
            key=r["key"], name=r["name"], parent_key=r["parent_key"], item_count=r["item_count"],
            project_id=r["project_id"],
        )
        for r in sorted(rows, key=path)
    ]


def paper_zotero_link(paper_id: str) -> tuple[str | None, str | None]:
    """(item key, "Open in Zotero" URL) for a paper mirrored from/to Zotero, else (None, None). Never raises."""
    try:
        row = db.conn().execute(
            "SELECT item_key FROM zotero_items WHERE paper_id = ? ORDER BY synced_at DESC, item_key LIMIT 1",
            (paper_id,),
        ).fetchone()
        if row is None:
            return None, None
        username = _state().get("username")
        url = f"https://www.zotero.org/{quote(username)}/items/{row['item_key']}" if username else None
        return row["item_key"], url
    except Exception:  # noqa: BLE001
        return None, None


# ------------------------------------------------------------------------------------------------
# Item → paper mapping
# ------------------------------------------------------------------------------------------------
_EXTRA_ARXIV = re.compile(r"^\s*arxiv\s*:\s*(\S+)", re.IGNORECASE | re.MULTILINE)
_EXTRA_DOI = re.compile(r"^\s*doi\s*:\s*(\S+)", re.IGNORECASE | re.MULTILINE)
_EXTRA_KEY = re.compile(r"^\s*citation key\s*:\s*(\S+)\s*$", re.IGNORECASE | re.MULTILINE)
_NOT_VENUE = re.compile(r"\b(arxiv|corr)\b", re.IGNORECASE)
_DATE = re.compile(r"^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?")


def normalize_doi(raw: str | None) -> str | None:
    """Lowercased DOI without resolver prefix, or None if it isn't one."""
    s = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", (raw or "").strip(), flags=re.IGNORECASE)
    s = s.rstrip(".").lower()
    return s if s.startswith("10.") and "/" in s else None


def _creator_name(cr: dict[str, Any]) -> str:
    if cr.get("name"):
        return " ".join(str(cr["name"]).split())
    return " ".join(f"{cr.get('firstName') or ''} {cr.get('lastName') or ''}".split())


def _parsed_date(item: dict[str, Any]) -> str | None:
    """YYYY-MM-DD from meta.parsedDate (or data.date when it is ISO-like); month/day default to 01."""
    raw = str((item.get("meta") or {}).get("parsedDate") or (item.get("data") or {}).get("date") or "")
    m = _DATE.match(raw.strip())
    if not m:
        return None
    month, day = m.group(2) or "01", m.group(3) or "01"
    if not ("01" <= month <= "12" and "01" <= day <= "31"):
        return None
    return f"{m.group(1)}-{month}-{day}"


@dataclass
class ItemInfo:
    """What an item says about its paper."""

    key: str
    version: int
    item_type: str
    title: str
    authors: list[str]
    abstract: str
    published_date: str | None
    url: str | None
    venue: str | None
    arxiv_id: str | None
    doi: str | None
    cite_key: str | None
    tags: list[str]
    collections: list[str]
    bibtex: str | None
    deleted: bool = False


def parse_item(item: dict[str, Any]) -> ItemInfo | None:
    """Item JSON (format=json, include=data[,bibtex]) → ItemInfo; None for attachments/notes/malformed."""
    data = item.get("data")
    key = item.get("key") or (data or {}).get("key")
    if not isinstance(data, dict) or not key:
        return None
    item_type = str(data.get("itemType") or "")
    if item_type in SKIP_TYPES:
        return None
    extra = str(data.get("extra") or "")
    doi_field = str(data.get("DOI") or "")
    url = str(data.get("url") or "").strip() or None

    aid = None
    m = _EXTRA_ARXIV.search(extra)
    for signal in (
        data.get("archiveID"), url, doi_field, m.group(1) if m else None, data.get("publicationTitle"),
    ):
        if isinstance(signal, str) and signal.strip():
            aid = arxiv.normalize_arxiv_id(signal)
            if aid:
                break
    if not doi_field:
        dm = _EXTRA_DOI.search(extra)
        doi_field = dm.group(1) if dm else ""
    doi = normalize_doi(doi_field)
    if doi and doi.startswith("10.48550/arxiv."):
        doi = None  # the arXiv DOI identifies the preprint, not a published version
    creators = [c for c in data.get("creators") or [] if isinstance(c, dict)]
    authors = [_creator_name(c) for c in creators if c.get("creatorType") == "author"]
    if not authors:
        authors = [_creator_name(c) for c in creators]
    venue = None
    for f in ("publicationTitle", "proceedingsTitle", "conferenceName", "bookTitle"):
        v = " ".join(str(data.get(f) or "").split())
        if v and not _NOT_VENUE.search(v):
            venue = v
            break
    km = _EXTRA_KEY.search(extra)
    cite_key = str(data.get("citationKey") or "").strip() or (km.group(1) if km else None)
    tags = papers.normalize_tags(t.get("tag") for t in data.get("tags") or [] if isinstance(t, dict))
    bib = item.get("bibtex")
    return ItemInfo(
        key=str(key),
        version=int(item.get("version") or data.get("version") or 0),
        item_type=item_type,
        title=" ".join(str(data.get("title") or "").split()),
        authors=[a for a in authors if a],
        abstract=str(data.get("abstractNote") or "").strip(),
        published_date=_parsed_date(item),
        url=url,
        venue=venue,
        arxiv_id=aid,
        doi=doi,
        cite_key=cite_key,
        tags=tags,
        collections=[str(k) for k in data.get("collections") or [] if k],
        bibtex=bib.strip() if isinstance(bib, str) and bib.strip() else None,
        deleted=bool(data.get("deleted")),
    )


def initial_status(tags: list[str], default_status: str) -> str:
    """Status for a paper first imported from Zotero: read/done tag → done, to-read tags → to_read."""
    tagset = set(tags)
    if tagset & DONE_TAGS:
        return "done"
    if tagset & TO_READ_TAGS:
        return "to_read"
    return default_status if default_status in ("to_read", "done") else "to_read"


def _match_paper(c: sqlite3.Connection, info: ItemInfo) -> str:
    """Canonical paper id for an item seen for the first time (merging with existing rows)."""
    if info.arxiv_id:
        row = c.execute("SELECT id FROM papers WHERE id = ? OR arxiv_id = ? LIMIT 1", (info.arxiv_id,) * 2).fetchone()
        return row["id"] if row else info.arxiv_id
    if info.doi:
        row = c.execute(
            "SELECT id FROM papers WHERE id = ? OR lower(doi) = ? ORDER BY id = ? DESC LIMIT 1",
            (f"doi:{info.doi}", info.doi, f"doi:{info.doi}"),
        ).fetchone()
        if row:
            return row["id"]
    if info.cite_key and info.title:
        row = c.execute(
            "SELECT id, title FROM papers WHERE lower(cite_key) = lower(?) LIMIT 1", (info.cite_key,)
        ).fetchone()
        if row and arxiv.title_similarity(row["title"], info.title) >= 0.9:
            return row["id"]
    return f"doi:{info.doi}" if info.doi else f"zotero:{info.key}"


def _paper_fields(info: ItemInfo, pid: str) -> dict[str, Any]:
    f: dict[str, Any] = {
        "id": pid,
        "title": info.title or None,
        "authors": info.authors,
        "abstract": info.abstract,
        "published_date": info.published_date,
        "source": "import",
        "tags": info.tags,
    }
    if info.arxiv_id:
        f["arxiv_id"] = info.arxiv_id
    else:
        f["url"] = info.url or (f"https://doi.org/{info.doi}" if info.doi else None)
    return f


# ------------------------------------------------------------------------------------------------
# Pull
# ------------------------------------------------------------------------------------------------
@dataclass
class _SyncStats:
    items_seen: int = 0
    skipped: int = 0
    unchanged: int = 0
    papers_created: int = 0
    papers_matched: int = 0
    arxiv_created: int = 0
    items_unlinked: int = 0
    project_papers_added: int = 0
    project_papers_removed: int = 0
    cite_keys_claimed: int = 0
    cite_key_conflicts: int = 0
    bibtex_stored: int = 0
    errors: int = 0
    touched_projects: set[int] = field(default_factory=set)
    error_samples: list[str] = field(default_factory=list)

    def error(self, msg: str) -> None:
        self.errors += 1
        if len(self.error_samples) < 10:
            self.error_samples.append(msg)


def _linked_projects(c: sqlite3.Connection) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for r in c.execute("SELECT id, zotero_collection_key AS k FROM projects WHERE zotero_collection_key IS NOT NULL"):
        out.setdefault(r["k"], []).append(int(r["id"]))
    return out


def _pending_for(c: sqlite3.Connection, project_id: int, paper_id: str) -> bool:
    return c.execute(
        "SELECT 1 FROM zotero_outbox WHERE project_id = ? AND paper_id = ? AND status = 'pending' LIMIT 1",
        (project_id, paper_id),
    ).fetchone() is not None


def _key_from_other_item(c: sqlite3.Connection, paper_id: str, item_key: str) -> bool:
    """Is the paper's current cite key the key of another Zotero item still mapped to it? Then that key
    stays: two items for one paper each have their own Better BibTeX key, and the paper keeps the one it
    got first instead of switching whenever either item changes. Once that item is gone, another may
    take over."""
    return c.execute(
        "SELECT 1 FROM zotero_items zi JOIN papers p ON p.id = zi.paper_id "
        "WHERE zi.paper_id = ? AND zi.item_key != ? AND zi.cite_key = p.cite_key LIMIT 1",
        (paper_id, item_key),
    ).fetchone() is not None


def _other_item_in(c: sqlite3.Connection, paper_id: str, item_key: str, coll: str) -> bool:
    return c.execute(
        "SELECT 1 FROM zotero_items zi, json_each(zi.collections) j "
        "WHERE zi.paper_id = ? AND zi.item_key != ? AND j.value = ? LIMIT 1",
        (paper_id, item_key, coll),
    ).fetchone() is not None


def _fill_venue_doi(c: sqlite3.Connection, pid: str, info: ItemInfo) -> None:
    if info.venue:
        c.execute("UPDATE papers SET venue = ? WHERE id = ? AND (venue IS NULL OR venue = '')", (info.venue, pid))
    if info.doi:
        c.execute("UPDATE papers SET doi = ? WHERE id = ? AND (doi IS NULL OR doi = '')", (info.doi, pid))


def _union_tags(c: sqlite3.Connection, pid: str, tags: list[str]) -> None:
    if not tags:
        return
    row = c.execute("SELECT tags FROM papers WHERE id = ?", (pid,)).fetchone()
    old = papers.normalize_tags(db.loads(row["tags"], []) if row else [])
    merged = papers.normalize_tags([*old, *tags])
    if merged != old:
        c.execute("UPDATE papers SET tags = ?, updated_at = ? WHERE id = ?", (db.dumps(merged), db.now_iso(), pid))


def _sync_projects(
    c: sqlite3.Connection, pid: str, item_key: str, old_cols: set[str], new_cols: set[str],
    linked: dict[str, list[int]], st: _SyncStats, now: str,
) -> None:
    """Apply an item's collection membership changes made in Zotero to linked projects (no push back)."""
    for coll in new_cols - old_cols:
        for project_id in linked.get(coll, []):
            if _pending_for(c, project_id, pid):
                continue  # a local change not yet pushed wins
            cur = c.execute(
                "INSERT INTO project_papers(project_id, paper_id, role, note, added_at) VALUES (?, ?, 'cite', '', ?) "
                "ON CONFLICT(project_id, paper_id) DO UPDATE SET role = 'cite' WHERE role != 'cite'",
                (project_id, pid, now),
            )
            if cur.rowcount:
                st.project_papers_added += 1
                st.touched_projects.add(project_id)
    for coll in old_cols - new_cols:
        for project_id in linked.get(coll, []):
            if _pending_for(c, project_id, pid) or _other_item_in(c, pid, item_key, coll):
                continue
            cur = c.execute(
                "DELETE FROM project_papers WHERE project_id = ? AND paper_id = ? AND role = 'cite'",
                (project_id, pid),
            )
            if cur.rowcount:
                st.project_papers_removed += 1
                st.touched_projects.add(project_id)


def _sync_item(
    c: sqlite3.Connection, item: dict[str, Any], st: _SyncStats, linked: dict[str, list[int]],
    default_status: str,
) -> None:
    info = parse_item(item)
    st.items_seen += 1
    if info is None:
        st.skipped += 1
        return
    if info.deleted:  # in the Zotero trash
        _drop_items(c, [info.key], linked, st)
        return
    prev = c.execute("SELECT paper_id, version, collections FROM zotero_items WHERE item_key = ?", (info.key,)).fetchone()
    if prev is not None and int(prev["version"]) >= info.version:
        st.unchanged += 1
        return
    pid = prev["paper_id"] if prev is not None else _match_paper(c, info)
    status = None if prev is not None else initial_status(info.tags, default_status)
    pid, created = papers.upsert_paper(_paper_fields(info, pid), origin=ORIGIN, status=status)
    if created:
        st.papers_created += 1
        st.arxiv_created += 1 if info.arxiv_id else 0
    elif prev is None:
        st.papers_matched += 1
    _fill_venue_doi(c, pid, info)
    if not created:
        _union_tags(c, pid, info.tags)
    if info.cite_key:
        if bibtex.claim_cite_key(pid, info.cite_key, source="zotero",
                                 replace=not _key_from_other_item(c, pid, info.key)):
            st.cite_keys_claimed += 1
        else:
            st.cite_key_conflicts += 1
    if info.bibtex and not info.arxiv_id:
        try:
            bibtex.store_entry(pid, info.bibtex, "zotero")
            st.bibtex_stored += 1
        except (ValueError, LookupError) as e:
            st.error(f"item {info.key}: BibTeX not stored ({e})")
    now = db.now_iso()
    old_cols = set(db.loads(prev["collections"], []) or []) if prev is not None else set()
    c.execute(
        "INSERT INTO zotero_items(item_key, paper_id, version, item_type, collections, cite_key, synced_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(item_key) DO UPDATE SET paper_id = excluded.paper_id, "
        "version = excluded.version, item_type = excluded.item_type, collections = excluded.collections, "
        "cite_key = excluded.cite_key, synced_at = excluded.synced_at",
        (info.key, pid, info.version, info.item_type, db.dumps(info.collections), info.cite_key or None, now),
    )
    _sync_projects(c, pid, info.key, old_cols, set(info.collections), linked, st, now)


def _drop_items(c: sqlite3.Connection, keys: list[str], linked: dict[str, list[int]], st: _SyncStats) -> None:
    """Items deleted or trashed in Zotero: they have left their collections, so linked projects stop
    citing their papers (with the same guards as a removal from a collection), and they lose their
    mapping. Papers stay. Unknown keys are ignored."""
    now = db.now_iso()
    for key in dict.fromkeys(keys):
        row = c.execute("SELECT paper_id, collections FROM zotero_items WHERE item_key = ?", (key,)).fetchone()
        if row is None:
            continue
        old_cols = set(db.loads(row["collections"], []) or [])
        _sync_projects(c, row["paper_id"], key, old_cols, set(), linked, st, now)
        c.execute("DELETE FROM zotero_items WHERE item_key = ?", (key,))
        st.items_unlinked += 1


def _touch_projects(c: sqlite3.Connection, project_ids: set[int], now: str) -> None:
    for project_id in project_ids:
        c.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))


def _drop_gone_item(item_key: str) -> None:
    """A push found the item deleted or in the Zotero trash: drop it as a pull would, so projects linked to
    its other collections stop citing the paper (the op being pushed is still pending, which keeps its
    own project's row) even though the next pull will no longer know the item."""
    st = _SyncStats()
    with db.transaction() as c:
        _drop_items(c, [item_key], _linked_projects(c), st)
        _touch_projects(c, st.touched_projects, db.now_iso())


def _store_collections(c: sqlite3.Connection, batch: list[Any], now: str) -> tuple[int, list[str]]:
    """Upsert collections into the mirror; returns (stored, keys of collections in the Zotero trash)."""
    n, trashed = 0, []
    for col in batch:
        data = col.get("data") if isinstance(col, dict) else None
        key = (col or {}).get("key") or (data or {}).get("key")
        if not isinstance(data, dict) or not key:
            continue
        if data.get("deleted"):  # Zotero 7 collection trash: treat like a deletion
            trashed.append(str(key))
            continue
        parent = data.get("parentCollection")
        c.execute(
            "INSERT INTO zotero_collections(key, name, parent_key, version, item_count, synced_at) "
            "VALUES (?, ?, ?, ?, 0, ?) ON CONFLICT(key) DO UPDATE SET name = excluded.name, "
            "parent_key = excluded.parent_key, version = excluded.version, synced_at = excluded.synced_at",
            (key, str(data.get("name") or key), parent if isinstance(parent, str) and parent else None,
             int(col.get("version") or data.get("version") or 0), now),
        )
        n += 1
    return n, trashed


def _delete_collections(c: sqlite3.Connection, keys: list[str], ctx: jobs.JobContext) -> int:
    n = 0
    now = db.now_iso()
    for key in keys:
        for p in c.execute("SELECT id, name FROM projects WHERE zotero_collection_key = ?", (key,)).fetchall():
            ctx.log(f"collection {key} was deleted in Zotero; project {p['name']!r} is no longer linked")
            c.execute(
                "UPDATE zotero_outbox SET status = 'superseded', updated_at = ? WHERE project_id = ? AND status = 'pending'",
                (now, p["id"]),
            )
            c.execute("UPDATE projects SET zotero_collection_key = NULL, updated_at = ? WHERE id = ?", (now, p["id"]))
        n += c.execute("DELETE FROM zotero_collections WHERE key = ?", (key,)).rowcount
    return n


def _check_still_connected(key: str) -> None:
    if _api_key() != key:
        raise ZoteroError("Zotero was disconnected during the sync; stopped")


def _refresh_key(client: Client) -> dict[str, Any]:
    """Re-validate the key (revocation, changed permissions) and update the stored access flags."""
    try:
        info = client.key_info()
    except ZoteroAuthError:
        raise ZoteroAuthError(
            "Zotero no longer accepts the API key (revoked or deleted); connect Zotero again with a new key"
        ) from None
    library, write = _access(info)
    if not library:
        raise ZoteroAuthError(
            "the Zotero API key no longer allows library access; edit it at zotero.org/settings/keys or connect a new key"
        )
    return _update_state(username=info.get("username") or _state().get("username"), can_write=write,
                         auth_error=False, last_error=None)


CHILD_TYPES = "attachment || note || annotation"
_HIGHLIGHT_TYPES = frozenset({"highlight", "underline"})
# Bump when _store_child changes what it keeps: the next sync then lists every child item again.
CHILDREN_FORMAT = 2
# Zotero's arXiv translator adds the paper's arXiv "Comment:" field as a child note; it is not the user's.
_ARXIV_COMMENT_NOTE = re.compile(r"\AComment:\s[^\n]*\Z")


def _note_url(key: str) -> str | None:
    username = _state().get("username")
    return f"https://www.zotero.org/{quote(str(username))}/items/{key}" if username else None


def _forget_children(c: sqlite3.Connection, keys: list[str]) -> set[str]:
    """Child items deleted or trashed in Zotero: drop their attachment rows, annotations and notes.
    Returns the papers whose annotations changed."""
    if not keys:
        return set()
    for i in range(0, len(keys), 500):
        part = keys[i:i + 500]
        c.execute(f"DELETE FROM zotero_attachments WHERE key IN ({','.join('?' * len(part))})", part)
    documents.delete_zotero_notes(keys)
    return annotations.delete_external(c, "zotero", keys)


def _store_child(c: sqlite3.Connection, item: dict[str, Any], counts: dict[str, int], touched: set[str],
                 standalone: list[tuple[str, dict[str, Any]]]) -> None:
    data = item.get("data") or {}
    key = str(item.get("key") or data.get("key") or "")
    kind = data.get("itemType")
    parent = data.get("parentItem") or None
    if not key:
        return
    if kind == "attachment":
        c.execute(
            "INSERT INTO zotero_attachments(key, parent_key, content_type, link_mode, filename, md5, version, synced_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET parent_key = excluded.parent_key, "
            "content_type = excluded.content_type, link_mode = excluded.link_mode, filename = excluded.filename, "
            "md5 = excluded.md5, version = excluded.version, synced_at = excluded.synced_at",
            (key, parent, data.get("contentType"), data.get("linkMode"), data.get("filename"), data.get("md5"),
             int(item.get("version") or 0), db.now_iso()),
        )
        counts["attachments"] += 1
        return
    if kind == "note":
        text = annotations.html_to_text(str(data.get("note") or ""))
        if not parent:
            standalone.append((key, {"text": text, "modified": data.get("dateModified")}))
            touched |= annotations.delete_external(c, "zotero", [key])   # was a child note before
            return
        row = c.execute("SELECT paper_id FROM zotero_items WHERE item_key = ?", (parent,)).fetchone()
        documents.delete_zotero_notes([key])                             # was standalone before
        if _ARXIV_COMMENT_NOTE.match(text):
            touched |= annotations.delete_external(c, "zotero", [key])
            counts["auto_notes"] += 1
            return
        if row is None or not text:
            touched |= annotations.delete_external(c, "zotero", [key])
            counts["unmatched"] += 1
            return
        annotations.upsert(c, row["paper_id"], "zotero", key, kind="note", text=text,
                           created_at=data.get("dateAdded"), updated_at=data.get("dateModified"))
        touched.add(row["paper_id"])
        counts["notes"] += 1
        return
    if kind == "annotation":
        row = c.execute(
            "SELECT zi.paper_id FROM zotero_attachments za JOIN zotero_items zi ON zi.item_key = za.parent_key "
            "WHERE za.key = ?", (parent,)).fetchone()
        a_type = str(data.get("annotationType") or "")
        text = str(data.get("annotationText") or "").strip()
        comment = annotations.html_to_text(str(data.get("annotationComment") or ""))
        if row is None or not (text or comment):
            touched |= annotations.delete_external(c, "zotero", [key])
            counts["unmatched"] += 1
            return
        label = str(data.get("annotationPageLabel") or "").strip()
        annotations.upsert(
            c, row["paper_id"], "zotero", key,
            kind="highlight" if a_type in _HIGHLIGHT_TYPES or text else "note",
            text=text if text else comment, comment=comment if text else "",
            color=data.get("annotationColor"), location=f"p. {label}" if label else None,
            created_at=data.get("dateAdded"), updated_at=data.get("dateModified"),
        )
        touched.add(row["paper_id"])
        counts["annotations"] += 1


def _sync_children(client: Client, key: str, ctx: jobs.JobContext) -> dict[str, int]:
    """Child items (attachments, notes, PDF annotations), listed with their own `children_version`, so the
    first run after this was added pulls all of them. Attachments are stored first: annotations reach
    their paper through the attachment they belong to."""
    state = _state()
    since = int(state.get("children_version") or 0) if state.get("children_format") == CHILDREN_FORMAT else 0
    params: dict[str, Any] = {"itemType": CHILD_TYPES, **({"since": since} if since else {})}
    ctx.progress("listing Zotero notes, annotations and attachments" + (f" changed since {since}" if since else ""))
    _check_still_connected(key)
    listing, version = client.versions("/items", params)
    gone: list[str] = []
    if since:
        deleted, _ = client.get_json("/deleted", {"since": since})
        gone += [str(k) for k in (deleted.get("items") or [])] if isinstance(deleted, dict) else []
        trashed, _ = client.versions("/items/trash", {"since": since, "itemType": CHILD_TYPES})
        gone += [k for k in trashed if k not in listing]
    fetched: list[dict[str, Any]] = []
    for batch in client.by_keys("/items", "itemKey", sorted(listing), {"format": "json", "include": "data"}):
        _check_still_connected(key)
        fetched += [it for it in batch if isinstance(it, dict)]
    order = {"attachment": 0, "note": 1, "annotation": 2}
    fetched.sort(key=lambda it: order.get(str((it.get("data") or {}).get("itemType")), 3))
    counts = {"attachments": 0, "notes": 0, "annotations": 0, "standalone_notes": 0, "auto_notes": 0, "unmatched": 0,
              "removed": 0}
    touched: set[str] = set()
    standalone: list[tuple[str, dict[str, Any]]] = []
    with db.transaction() as c:
        if not since:   # full listing: mirrored children missing from it are gone
            known = {r["key"] for r in c.execute("SELECT key FROM zotero_attachments")}
            known |= {r["external_id"] for r in c.execute("SELECT external_id FROM paper_annotations WHERE source = 'zotero'")}
            known |= {r["external_id"] for r in c.execute("SELECT external_id FROM documents WHERE kind = 'zotero_note'")}
            gone += [k for k in known if k not in listing]
        counts["removed"] = len(set(gone))
        touched |= _forget_children(c, list(dict.fromkeys(gone)))
        for item in fetched:
            try:
                _store_child(c, item, counts, touched, standalone)
            except Exception as e:  # noqa: BLE001 - one odd child must not stop the sync
                log.warning("zotero child item %s failed: %s", item.get("key"), e)
    for note_key, note in standalone:
        documents.upsert_synced(
            kind="zotero_note", source_id=None, external_id=note_key, title=annotations.note_title(note["text"]),
            body=note["text"], format="markdown", url=_note_url(note_key), origin="zotero",
            modified_at=note["modified"],
        )
        counts["standalone_notes"] += 1
    for pid in touched:
        annotations.refresh_paper_text(pid)
    if standalone:
        passages.submit_embed()
    _update_state(children_version=version if version is not None else since, children_format=CHILDREN_FORMAT)
    ctx.progress(
        f"notes & annotations: {counts['notes']} notes and {counts['annotations']} annotations on papers, "
        f"{counts['standalone_notes']} standalone notes, {counts['attachments']} attachments, {counts['removed']} removed"
    )
    return counts


def _sync(ctx: jobs.JobContext) -> dict[str, Any]:
    key = _api_key()
    if not key or not _state().get("user_id"):
        raise ZoteroError("Zotero is not connected; add an API key in Settings → Zotero")
    st = _SyncStats()
    with _client() as client:
        ctx.progress("checking the Zotero API key")
        state = _refresh_key(client)
        since = int(state.get("library_version") or 0)
        default_status = state.get("default_status") or "to_read"
        versions: list[int] = []  # library version of each listing; the pass reflects the oldest one
        mode = f"changes since library version {since}" if since else "full library"
        params: dict[str, Any] = {"since": since} if since else {}

        def listed(found: tuple[Any, int | None]) -> Any:
            versions.extend([found[1]] if found[1] is not None else [])
            return found[0]

        ctx.progress(f"fetching collections ({mode})")
        n_coll = 0
        coll_gone: list[str] = []
        changed_colls = listed(client.versions("/collections", params))
        for batch in client.by_keys("/collections", "collectionKey", sorted(changed_colls)):
            _check_still_connected(key)
            with db.transaction() as c:
                stored, in_trash = _store_collections(c, batch, db.now_iso())
            n_coll += stored
            coll_gone += in_trash
        deleted: dict[str, Any] = {}
        gone: list[str] = []      # items deleted or moved to the trash in Zotero
        if since:
            _check_still_connected(key)
            deleted = listed(client.get_json("/deleted", {"since": since}))
            deleted = deleted if isinstance(deleted, dict) else {}
            gone += [str(k) for k in deleted.get("items") or []]
            gone += list(listed(client.versions("/items/trash", {"since": since})))
        with db.transaction() as c:
            coll_gone += [str(k) for k in deleted.get("collections") or []]
            n_coll_deleted = _delete_collections(c, coll_gone, ctx)
        ctx.progress(f"collections: {n_coll} new or changed, {n_coll_deleted} deleted; listing items ({mode})")

        _check_still_connected(key)
        changed = listed(client.versions("/items/top", params))   # trashed items are not listed
        with db.transaction() as c:
            if not since:  # the whole library was listed: mirrored items missing from it are gone
                gone += [r["item_key"] for r in c.execute("SELECT item_key FROM zotero_items")
                         if r["item_key"] not in changed]
            # Before the items: the item listing is newer, so an item restored from the trash since the
            # trash listing is dropped here and synced again below.
            _drop_items(c, gone, _linked_projects(c), st)
            known = {r["item_key"]: int(r["version"]) for r in c.execute("SELECT item_key, version FROM zotero_items")}
        todo = [k for k, v in sorted(changed.items(), key=lambda kv: (kv[1], kv[0])) if known.get(k, -1) < v]
        total = len(changed)
        st.items_seen = st.unchanged = total - len(todo)   # already mirrored at that version (e.g. our pushes)
        item_params = {"format": "json", "include": "data,bibtex", "includeTrashed": 1}
        page = 0
        for batch in client.by_keys("/items", "itemKey", todo, item_params):
            _check_still_connected(key)
            page += 1
            with db.transaction() as c:
                linked = _linked_projects(c)
                for item in batch:
                    if not isinstance(item, dict):
                        continue
                    try:
                        _sync_item(c, item, st, linked, default_status)
                    except Exception as e:  # noqa: BLE001 - one odd item must not stop a large sync
                        st.error(f"item {item.get('key')}: {type(e).__name__}: {e}")
                        log.warning("zotero item %s failed: %s", item.get("key"), e)
            ctx.progress(
                f"items: {min(st.items_seen, total)}/{total} processed (page {page}) — "
                f"{st.papers_created} new papers, {st.papers_matched} matched existing, {st.unchanged} unchanged"
            )

        children = _sync_children(client, key, ctx)

        _check_still_connected(key)
        now = db.now_iso()
        with db.transaction() as c:
            c.execute(
                "UPDATE zotero_collections SET item_count = (SELECT count(*) FROM zotero_items zi, "
                "json_each(zi.collections) j WHERE j.value = zotero_collections.key)"
            )
            _touch_projects(c, st.touched_projects, now)
            new_version = min(versions) if versions else since
            _update_state(library_version=new_version, last_error=None, last_sync_at=now)

    for msg in st.error_samples:
        ctx.log(msg)
    if st.cite_key_conflicts:
        ctx.log(
            f"{st.cite_key_conflicts} Zotero citation keys not applied (the paper's key came from a .bib import, "
            "was set by hand or came from another Zotero item for the same paper, or another paper uses the key)"
        )
    if st.papers_created:
        if st.arxiv_created:
            ctx.chain("enrich")
        ctx.chain("embed")
    if (st.papers_created or children.get("attachments")) and "fulltext" in jobs.registered_kinds():
        ctx.chain("fulltext")      # new papers, or PDFs stored in Zotero that papers without a text can use
    summary = (
        f"done: {st.items_seen} items ({st.papers_created} new papers, {st.papers_matched} matched existing, "
        f"{st.unchanged} unchanged, {st.skipped} attachments/notes skipped), {st.items_unlinked} unlinked, "
        f"project papers +{st.project_papers_added}/-{st.project_papers_removed}"
        + (f", {st.errors} errors" if st.errors else "")
    )
    ctx.progress(summary)
    return {
        "library_version": new_version,
        "full": not since,
        "collections_changed": n_coll,
        "collections_deleted": n_coll_deleted,
        "items_seen": st.items_seen,
        "skipped": st.skipped,
        "unchanged": st.unchanged,
        "papers_created": st.papers_created,
        "papers_matched": st.papers_matched,
        "items_unlinked": st.items_unlinked,
        "project_papers_added": st.project_papers_added,
        "project_papers_removed": st.project_papers_removed,
        "cite_keys_claimed": st.cite_keys_claimed,
        "cite_key_conflicts": st.cite_key_conflicts,
        "bibtex_stored": st.bibtex_stored,
        "errors": st.errors,
        "children": children,
    }


@jobs.job("zotero_sync", "Import the Zotero library (incremental) and update projects linked to collections")
def run_sync(ctx: jobs.JobContext) -> dict[str, Any]:
    with _lock:
        try:
            return _sync(ctx)
        except ZoteroAuthError as e:
            _mark_auth_error(str(e))
            raise


# ------------------------------------------------------------------------------------------------
# Outbox (push)
# ------------------------------------------------------------------------------------------------
def _enqueue(
    c: sqlite3.Connection, op: str, project_id: int, paper_id: str | None, args: dict[str, Any], now: str,
) -> int:
    """Insert a pending op, superseding older pending ops for the same (project, paper) / project."""
    if paper_id is None:
        c.execute(
            "UPDATE zotero_outbox SET status = 'superseded', updated_at = ? WHERE project_id = ? AND status = 'pending'",
            (now, project_id),
        )
    else:
        c.execute(
            "UPDATE zotero_outbox SET status = 'superseded', updated_at = ? "
            "WHERE project_id = ? AND paper_id = ? AND status = 'pending'",
            (now, project_id, paper_id),
        )
    cur = c.execute(
        "INSERT INTO zotero_outbox(op, project_id, paper_id, args, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 'pending', ?, ?)",
        (op, project_id, paper_id, db.dumps(args), now, now),
    )
    return int(cur.lastrowid)


def submit_push() -> None:
    """Kick the push job. Never raises."""
    try:
        jobs.submit("zotero_push", trigger="chain")
    except Exception as e:  # noqa: BLE001 - the scheduler retries pending ops
        log.warning("could not submit zotero_push: %s", e)


def on_project_paper_changed(project_id: int, paper_id: str, role: str | None) -> None:
    """Hook for projects.py after a project-paper change (role None = removed). Never raises.

    When the project is linked to a collection and the key can write: 'cite' → add the paper's item to
    the collection, removal or 'related' → take it out; older pending ops for the pair are superseded.
    Called inside an open transaction the op joins it and the push waits for the scheduler (≤10 min).
    """
    try:
        if not can_write():
            return
        c = db.conn()
        row = c.execute("SELECT zotero_collection_key AS k FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is None or not row["k"]:
            return
        op = "add_to_collection" if role == "cite" else "remove_from_collection"
        with db.transaction() as tc:
            _enqueue(tc, op, project_id, paper_id, {"collection_key": row["k"]}, db.now_iso())
        if not c.in_transaction:
            submit_push()
    except Exception as e:  # noqa: BLE001 - a Zotero problem must never fail the user's edit
        log.warning("zotero: could not queue %s for project %s / %s: %s", role, project_id, paper_id, e)


def _write_token(op: sqlite3.Row) -> str:
    """Stable per op, so a retried POST that already succeeded is answered with 412 instead of a duplicate."""
    return hashlib.md5(f"ra:{op['id']}:{op['created_at']}:{_state().get('user_id')}".encode()).hexdigest()


def _record_created(item_key: str, paper_id: str, version: int, item_type: str, collections: list[str]) -> None:
    db.conn().execute(
        "INSERT OR REPLACE INTO zotero_items(item_key, paper_id, version, item_type, collections, synced_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (item_key, paper_id, version, item_type, db.dumps(collections), db.now_iso()),
    )


def _record_patch(item_key: str, seen_version: int, new_version: int | None, coll: str, add: bool) -> None:
    """Mirror our own collection change. The mirror version only advances when it was current before the
    PATCH; otherwise the item changed in Zotero since the last pull and that pull must still see it (and
    diff its collections against what we already know plus this change)."""
    c = db.conn()
    row = c.execute("SELECT version, collections FROM zotero_items WHERE item_key = ?", (item_key,)).fetchone()
    if row is None:
        return
    known = [k for k in db.loads(row["collections"], []) or [] if k != coll] + ([coll] if add else [])
    version = new_version if new_version and int(row["version"]) >= seen_version else int(row["version"])
    c.execute(
        "UPDATE zotero_items SET version = ?, collections = ?, synced_at = ? WHERE item_key = ?",
        (version, db.dumps(known), db.now_iso(), item_key),
    )


def _set_item_collections(client: Client, item_key: str, coll: str, add: bool) -> str:
    """Add/remove `coll` on an item (GET version → PATCH If-Unmodified-Since-Version; 412 → refetch once)."""
    for attempt in (1, 2):
        obj = client.get_item(item_key)
        data = obj["data"]
        version = int(obj.get("version") or data.get("version") or 0)
        cols = [str(k) for k in data.get("collections") or []]
        if data.get("deleted"):
            raise ZoteroNotFound(f"item {item_key} is in the Zotero trash")
        if (coll in cols) == add:
            return "already in the collection" if add else "not in the collection"
        new_cols = [*cols, coll] if add else [k for k in cols if k != coll]
        try:
            new_version = client.patch_item(item_key, {"collections": new_cols}, version)
        except ZoteroPreconditionFailed:
            if attempt == 2:
                raise ZoteroError(f"item {item_key} kept changing in Zotero while updating it; will retry") from None
            continue
        _record_patch(item_key, version, new_version, coll, add)
        return ("added item " if add else "removed item ") + item_key
    raise AssertionError("unreachable")  # pragma: no cover


_CONF = re.compile(
    r"\b(conference|proceedings|proc\.|workshop|symposium|neural information processing systems|findings of|"
    r"annual meeting|neurips|nips|icml|iclr|cvpr|iccv|eccv|acl|emnlp|"
    r"naacl|coling|aaai|ijcai|kdd|sigir|uai|aistats|colt|corl|icra|iros|interspeech|icassp|sigmod|vldb|osdi|"
    r"sosp|nsdi|mlsys|chi|uist|www)\b",
    re.IGNORECASE,
)
_PARTICLES = frozenset({"van", "von", "der", "den", "de", "del", "della", "di", "da", "du", "le", "la", "dos",
                        "das", "ten", "ter", "bin", "al", "el", "st."})


def creator_for(name: str) -> dict[str, str]:
    """"First Last" (or "Last, First") → Zotero creator; single words become a one-field name."""
    name = " ".join(name.split())
    if "," in name:
        last, first = (p.strip() for p in name.split(",", 1))
        return {"creatorType": "author", "firstName": first, "lastName": last}
    parts = name.split(" ")
    if len(parts) == 1:
        return {"creatorType": "author", "name": name}
    i = len(parts) - 1
    while i > 1 and parts[i - 1].lower() in _PARTICLES:
        i -= 1
    return {"creatorType": "author", "firstName": " ".join(parts[:i]), "lastName": " ".join(parts[i:])}


def item_for_paper(paper: dict[str, Any], cite_key: str, collection_key: str) -> dict[str, Any]:
    """New Zotero item JSON for a paper: preprint for arXiv, conferencePaper/journalArticle with a venue."""
    aid = paper.get("arxiv_id")
    venue = (paper.get("venue") or "").strip()
    doi = (paper.get("doi") or "").strip()
    url = paper.get("url") or ""
    if aid:
        url = arxiv.abs_url(aid)
    elif "alphaxiv.org" in url:
        url = ""
    extra = [f"Citation Key: {cite_key}"]
    item: dict[str, Any] = {
        "title": paper.get("title") or paper["id"],
        "creators": [creator_for(a) for a in paper.get("authors") or [] if a and a.strip()],
        "abstractNote": paper.get("abstract") or "",
        "date": paper.get("published_date") or "",
        "url": url,
    }
    if venue:
        entry_type = re.match(r"\s*@\s*(\w+)", paper.get("bibtex") or "")
        conference = (entry_type.group(1).lower() in ("inproceedings", "conference", "proceedings")
                      if entry_type else bool(_CONF.search(venue)))
        if conference:
            item.update(itemType="conferencePaper", proceedingsTitle=venue)
        else:
            item.update(itemType="journalArticle", publicationTitle=venue)
        if doi:
            item["DOI"] = doi
        if aid:
            extra.insert(0, f"arXiv: {aid}")
    elif aid:
        item.update(
            itemType="preprint", archiveID=f"arXiv:{aid}", repository="arXiv", DOI=f"10.48550/arXiv.{aid}",
        )
    elif doi:
        item.update(itemType="journalArticle", DOI=doi)
    else:
        item["itemType"] = "document"
    item["extra"] = "\n".join(extra)
    item["collections"] = [collection_key]
    return {k: v for k, v in item.items() if v not in ("", None)}


def _items_of(paper_id: str) -> list[sqlite3.Row]:
    return db.conn().execute(
        "SELECT item_key, collections FROM zotero_items WHERE paper_id = ? ORDER BY synced_at DESC, item_key",
        (paper_id,),
    ).fetchall()


def _find_remote_item(client: Client, paper: dict[str, Any]) -> ItemInfo | None:
    """An item for `paper` added in Zotero since the last pull (title quick search), to avoid duplicates."""
    title = " ".join((paper.get("title") or "").split())
    if len(title) < 8 or title == paper["id"]:
        return None
    found, _ = client.get_json("/items/top", {"q": title[:200], "qmode": "titleCreatorYear", "format": "json",
                                              "include": "data", "limit": 10})
    aid, doi = paper.get("arxiv_id"), (paper.get("doi") or "").lower() or None
    for item in found if isinstance(found, list) else []:
        info = parse_item(item) if isinstance(item, dict) else None
        if info is None or info.deleted or db.conn().execute(
            "SELECT 1 FROM zotero_items WHERE item_key = ?", (info.key,)
        ).fetchone():
            continue  # already mirrored, so it belongs to another paper
        if (aid and info.arxiv_id == aid) or (doi and info.doi == doi):
            return info
        if not (aid and info.arxiv_id) and arxiv.title_similarity(title, info.title) >= 0.95:
            return info
    return None


def _op_add(client: Client, op: sqlite3.Row, args: dict[str, Any]) -> str:
    c = db.conn()
    coll = str(args.get("collection_key") or "")
    proj = c.execute("SELECT zotero_collection_key AS k FROM projects WHERE id = ?", (op["project_id"],)).fetchone()
    if proj is None or proj["k"] != coll:
        return "skipped: project no longer linked to this collection"
    role = c.execute(
        "SELECT role FROM project_papers WHERE project_id = ? AND paper_id = ?", (op["project_id"], op["paper_id"])
    ).fetchone()
    if role is None or role["role"] != "cite":
        return "skipped: paper is no longer cited by the project"
    paper = papers.get_paper(op["paper_id"])
    if paper is None:
        return "skipped: paper no longer exists"
    items = sorted(_items_of(paper["id"]), key=lambda r: coll not in (db.loads(r["collections"], []) or []))
    for it in items:
        try:
            return _set_item_collections(client, it["item_key"], coll, add=True)
        except ZoteroNotFound:
            _drop_gone_item(it["item_key"])  # gone from Zotero (or trashed): try the next / create one
    found = _find_remote_item(client, paper)
    if found is not None:
        # Adopt it at version 0 so the next pull still merges its fields, tags and other collections.
        c.execute(
            "INSERT OR IGNORE INTO zotero_items(item_key, paper_id, version, item_type, collections, synced_at) "
            "VALUES (?, ?, 0, ?, '[]', ?)",
            (found.key, paper["id"], found.item_type, db.now_iso()),
        )
        return "found existing item: " + _set_item_collections(client, found.key, coll, add=True)
    cite_key = bibtex.ensure_cite_key(paper["id"])
    obj = item_for_paper(paper, cite_key, coll)
    try:
        made = client.create("items", obj, _write_token(op))
    except ZoteroPreconditionFailed:
        submit_sync_soon()
        return "already created by an earlier attempt (the next sync maps it)"
    _record_created(str(made["key"]), paper["id"], int(made.get("version") or 0), obj["itemType"], [coll])
    return f"created {obj['itemType']} {made['key']}"


def _op_remove(client: Client, op: sqlite3.Row, args: dict[str, Any]) -> str:
    coll = str(args.get("collection_key") or "")
    notes = []
    for it in _items_of(op["paper_id"]):
        try:
            notes.append(_set_item_collections(client, it["item_key"], coll, add=False))
        except ZoteroNotFound:
            _drop_gone_item(it["item_key"])
    return "; ".join(notes) or "paper has no Zotero item; nothing to remove"


def _op_create_collection(client: Client, op: sqlite3.Row, args: dict[str, Any]) -> str:
    c = db.conn()
    proj = c.execute("SELECT id, name FROM projects WHERE id = ?", (op["project_id"],)).fetchone()
    if proj is None:
        return "skipped: project no longer exists"
    name = proj["name"] or str(args.get("name") or "Research Assist project")
    try:
        made = client.create("collections", {"name": name, "parentCollection": False}, _write_token(op))
    except ZoteroPreconditionFailed:
        raise ZoteroError(
            "Zotero says this collection was already created by an earlier attempt; link it from the list instead"
        ) from None
    key = str(made["key"])
    now = db.now_iso()
    with db.transaction() as tc:
        tc.execute(
            "INSERT INTO zotero_collections(key, name, parent_key, version, item_count, synced_at) "
            "VALUES (?, ?, NULL, ?, 0, ?) ON CONFLICT(key) DO UPDATE SET name = excluded.name",
            (key, name, int(made.get("version") or 0), now),
        )
        tc.execute("UPDATE projects SET zotero_collection_key = ?, updated_at = ? WHERE id = ?", (key, now, proj["id"]))
        cites = tc.execute(
            "SELECT paper_id FROM project_papers WHERE project_id = ? AND role = 'cite' ORDER BY added_at", (proj["id"],)
        ).fetchall()
        for r in cites:
            tc.execute(
                "INSERT INTO zotero_outbox(op, project_id, paper_id, args, status, created_at, updated_at) "
                "VALUES ('add_to_collection', ?, ?, ?, 'pending', ?, ?)",
                (proj["id"], r["paper_id"], db.dumps({"collection_key": key}), now, now),
            )
    return f"created collection {key} ({name!r}); queued {len(cites)} citations"


_OPS = {
    "add_to_collection": _op_add,
    "remove_from_collection": _op_remove,
    "create_collection": _op_create_collection,
}


def submit_sync_soon() -> None:
    try:
        jobs.submit("zotero_sync", trigger="chain")
    except Exception as e:  # noqa: BLE001
        log.warning("could not submit zotero_sync: %s", e)


def _finish_op(op_id: int, status: str, note: str | None, *, attempt: bool = False) -> None:
    db.conn().execute(
        "UPDATE zotero_outbox SET status = ?, last_error = ?, attempts = attempts + ?, updated_at = ? "
        "WHERE id = ? AND status = 'pending'",
        (status, note, 1 if attempt else 0, db.now_iso(), op_id),
    )


def _run_op(client: Client, op: sqlite3.Row) -> tuple[bool, str]:
    """Apply one op and record the outcome. Returns (ok, note). ZoteroAuthError propagates."""
    fn = _OPS.get(op["op"])
    if fn is None:
        _finish_op(op["id"], "failed", f"unknown op {op['op']!r}")
        return False, f"unknown op {op['op']!r}"
    try:
        note = fn(client, op, db.loads(op["args"], {}) or {})
    except ZoteroAuthError as e:
        _finish_op(op["id"], "pending", str(e), attempt=True)
        raise
    except (ZoteroError, LookupError, ValueError) as e:
        failed = int(op["attempts"]) + 1 >= MAX_ATTEMPTS
        _finish_op(op["id"], "failed" if failed else "pending", str(e), attempt=True)
        return False, str(e)
    _finish_op(op["id"], "done", note, attempt=True)
    return True, note


def _handle_write_auth_error(client: Client, message: str) -> str:
    """A write got 403: either write access was removed (fail pending ops) or the key is gone."""
    try:
        info = client.key_info()
    except ZoteroAuthError:
        msg = "Zotero no longer accepts the API key (revoked or deleted); connect Zotero again"
        _mark_auth_error(msg)
        return msg
    library, write = _access(info)
    if library and not write:
        msg = "the Zotero API key is read-only now; pending changes were not pushed (reconnect with write access)"
        _update_state(can_write=False, last_error=msg)
        _fail_pending(msg)
        return msg
    _update_state(last_error=message)
    return message


def _fail_pending(msg: str) -> int:
    return db.conn().execute(
        "UPDATE zotero_outbox SET status = 'failed', last_error = ?, updated_at = ? WHERE status = 'pending'",
        (msg, db.now_iso()),
    ).rowcount


def _push(ctx: jobs.JobContext) -> dict[str, Any]:
    key = _api_key()
    st = _state()
    if not key or not st.get("user_id") or st.get("auth_error"):
        ctx.progress("Zotero is not connected; nothing pushed")
        return {"done": 0, "failed": 0, "retrying": 0, "skipped": "not connected"}
    if not st.get("can_write"):
        n = _fail_pending("the Zotero API key is read-only; reconnect with 'Allow write access' to push changes")
        ctx.progress(f"Zotero key is read-only; {n} pending changes marked failed")
        return {"done": 0, "failed": n, "retrying": 0}
    done = failed = retrying = 0
    attempted: set[int] = set()
    with _client() as client:
        while True:
            if _api_key() != key:
                raise ZoteroError("Zotero was disconnected during the push; stopped")
            ops = [
                r for r in db.conn().execute(
                    "SELECT * FROM zotero_outbox WHERE status = 'pending' ORDER BY id LIMIT ?",
                    (OP_BATCH + len(attempted),),
                ).fetchall()
                if r["id"] not in attempted
            ][:OP_BATCH]
            if not ops:
                break
            for op in ops:
                attempted.add(int(op["id"]))
                try:
                    ok, note = _run_op(client, op)
                except ZoteroAuthError as e:
                    raise ZoteroAuthError(_handle_write_auth_error(client, str(e))) from None
                if ok:
                    done += 1
                    ctx.log(f"{op['op']} #{op['id']} ({op['paper_id'] or 'project ' + str(op['project_id'])}): {note}")
                else:
                    final = int(op["attempts"]) + 1 >= MAX_ATTEMPTS
                    failed += final
                    retrying += not final
                    ctx.log(f"{op['op']} #{op['id']} {'failed' if final else 'will retry'}: {note}")
            ctx.progress(f"pushed {done} changes to Zotero ({failed} failed, {retrying} to retry)")
    if not attempted:
        ctx.progress("no pending Zotero changes")
    return {"done": done, "failed": failed, "retrying": retrying}


@jobs.job("zotero_push", "Push project citation changes to the linked Zotero collections")
def run_push(ctx: jobs.JobContext) -> dict[str, Any]:
    with _lock:
        return _push(ctx)


# ------------------------------------------------------------------------------------------------
# Project links (used by routes/zotero.py)
# ------------------------------------------------------------------------------------------------
def _project_row(c: sqlite3.Connection, project_id: int) -> sqlite3.Row:
    row = c.execute("SELECT id, name, zotero_collection_key FROM projects WHERE id = ?", (project_id,)).fetchone()
    if row is None:
        raise LookupError(f"project not found: {project_id}")
    return row


def link_project(project_id: int, collection_key: str) -> None:
    """Link a project to a mirrored collection and reconcile: the collection's items become 'cite' papers
    of the project; the project's other citations are queued for adding to the collection (write keys).
    Raises LookupError (unknown project) or ZoteroLinkError."""
    if not is_connected():
        raise ZoteroLinkError("connect Zotero first (Settings → Zotero)")
    now = db.now_iso()
    write = can_write()
    queued = 0
    with db.transaction() as c:
        proj = _project_row(c, project_id)
        coll = c.execute("SELECT key, name FROM zotero_collections WHERE key = ?", (collection_key,)).fetchone()
        if coll is None:
            raise ZoteroLinkError(
                f"unknown Zotero collection {collection_key!r}; run a Zotero sync if you just created it"
            )
        other = c.execute(
            "SELECT name FROM projects WHERE zotero_collection_key = ? AND id != ?", (collection_key, project_id)
        ).fetchone()
        if other is not None:
            raise ZoteroLinkError(f"collection {coll['name']!r} is already linked to project {other['name']!r}", 409)
        if proj["zotero_collection_key"] != collection_key:
            c.execute(
                "UPDATE zotero_outbox SET status = 'superseded', updated_at = ? WHERE project_id = ? AND status = 'pending'",
                (now, project_id),
            )
        c.execute("UPDATE projects SET zotero_collection_key = ?, updated_at = ? WHERE id = ?",
                  (collection_key, now, project_id))
        c.execute(
            "INSERT OR IGNORE INTO project_papers(project_id, paper_id, role, note, added_at) "
            "SELECT DISTINCT ?, zi.paper_id, 'cite', '', ? FROM zotero_items zi, json_each(zi.collections) j "
            "WHERE j.value = ?",
            (project_id, now, collection_key),
        )
        if write:
            missing = c.execute(
                "SELECT pp.paper_id FROM project_papers pp WHERE pp.project_id = ? AND pp.role = 'cite' AND NOT EXISTS ("
                "SELECT 1 FROM zotero_items zi, json_each(zi.collections) j "
                "WHERE zi.paper_id = pp.paper_id AND j.value = ?) ORDER BY pp.added_at",
                (project_id, collection_key),
            ).fetchall()
            for r in missing:
                _enqueue(c, "add_to_collection", project_id, r["paper_id"], {"collection_key": collection_key}, now)
            queued = len(missing)
    if queued:
        submit_push()


def unlink_project(project_id: int) -> None:
    """Stop syncing a project with its collection (nothing changes in Zotero). LookupError if unknown."""
    now = db.now_iso()
    with db.transaction() as c:
        _project_row(c, project_id)
        c.execute(
            "UPDATE zotero_outbox SET status = 'superseded', updated_at = ? WHERE project_id = ? AND status = 'pending'",
            (now, project_id),
        )
        c.execute("UPDATE projects SET zotero_collection_key = NULL, updated_at = ? WHERE id = ?", (now, project_id))


def create_project_collection(project_id: int, *, wait_s: float = 20.0) -> bool:
    """Create a collection named after the project and link it (needs write access).

    The op is queued and run right away when no other sync/push holds the lock within `wait_s`
    (returns True once linked); otherwise the push job does it shortly (returns False). Raises
    LookupError, ZoteroLinkError, or ZoteroError when Zotero refuses (the op is then cancelled).
    """
    if not is_connected():
        raise ZoteroLinkError("connect Zotero first (Settings → Zotero)")
    if not can_write():
        raise ZoteroLinkError(
            "your Zotero API key is read-only; reconnect with a key that has 'Allow write access' to create collections"
        )
    with db.transaction() as c:
        proj = _project_row(c, project_id)
        op_id = _enqueue(c, "create_collection", project_id, None, {"name": proj["name"]}, db.now_iso())
    if not _lock.acquire(timeout=wait_s):
        submit_push()
        return False
    try:
        op = db.conn().execute("SELECT * FROM zotero_outbox WHERE id = ?", (op_id,)).fetchone()
        if op is None or op["status"] != "pending":
            return False
        with _client() as client:
            try:
                ok, note = _run_op(client, op)
            except ZoteroAuthError as e:
                msg = _handle_write_auth_error(client, str(e))
                _finish_op(op_id, "superseded", msg)
                raise ZoteroAuthError(msg) from None
        if not ok:
            _finish_op(op_id, "superseded", note)
            raise ZoteroError(f"Zotero could not create the collection: {note}")
    finally:
        _lock.release()
    submit_push()  # the project's citations were queued for the new collection
    return True
