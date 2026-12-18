"""A stateful fake of the Zotero Web API v3 (one user library) for respx, plus test helpers.

Objects are shaped like real API responses (key, version, library, links, meta, data{...}); listings
honour since / start / limit / sort / include / format=versions / itemKey / collectionKey / itemType and send
Total-Results and Last-Modified-Version; PATCH
checks If-Unmodified-Since-Version (412); POST honours Zotero-Write-Token (412 on reuse) and returns the
multi-write result shape. Every request is recorded in `fake.requests`; `fake.inject(...)` queues a
canned response (or a callable, which can call `fake.respond` and then change the library) for the next
matching request.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

import httpx

from research_assist import config, db

UID = 475425
USERNAME = "jdoe-research"
KEY = "P9NiFoyLeZu2bZNvvuQPDWsd"
API = "https://api.zotero.org"

LIBRARY = {
    "type": "user", "id": UID, "name": USERNAME,
    "links": {"alternate": {"href": f"https://www.zotero.org/{USERNAME}", "type": "text/html"}},
}


def key_info(*, library: bool = True, write: bool = True) -> dict[str, Any]:
    user: dict[str, Any] = {"library": library, "files": library, "notes": library}
    if write:
        user["write"] = True
    return {
        "key": KEY, "userID": UID, "username": USERNAME, "displayName": "J. Doe",
        "access": {"user": user, "groups": {"all": {"library": True, "write": write}}},
    }


def collection_json(key: str, version: int, name: str, parent: str | None = None, num_items: int = 0) -> dict[str, Any]:
    return {
        "key": key, "version": version, "library": LIBRARY,
        "links": {
            "self": {"href": f"{API}/users/{UID}/collections/{key}", "type": "application/json"},
            "alternate": {"href": f"https://www.zotero.org/{USERNAME}/collections/{key}", "type": "text/html"},
        },
        "meta": {"numCollections": 0, "numItems": num_items},
        "data": {"key": key, "version": version, "name": name, "parentCollection": parent or False, "relations": {}},
    }


_TEMPLATE: dict[str, Any] = {
    "itemType": "journalArticle", "title": "", "creators": [], "abstractNote": "", "date": "", "url": "",
    "accessDate": "", "extra": "", "tags": [], "collections": [], "relations": {},
}


def item_json(
    key: str, version: int, data: dict[str, Any], *, added: str, parsed_date: str | None = None,
    bibtex: str | None = None,
) -> dict[str, Any]:
    d = {**_TEMPLATE, **data, "key": key, "version": version, "dateAdded": added, "dateModified": added}
    creators = d.get("creators") or []
    summary = (creators[0].get("lastName") or creators[0].get("name") or "") if creators else ""
    out: dict[str, Any] = {
        "key": key, "version": version, "library": LIBRARY,
        "links": {
            "self": {"href": f"{API}/users/{UID}/items/{key}", "type": "application/json"},
            "alternate": {"href": f"https://www.zotero.org/{USERNAME}/items/{key}", "type": "text/html"},
        },
        "meta": {"creatorSummary": summary, "numChildren": 1},
        "data": d,
    }
    if parsed_date:
        out["meta"]["parsedDate"] = parsed_date
    if bibtex:
        out["_bibtex"] = bibtex
    return out


class FakeZotero:
    def __init__(self) -> None:
        self.version = 1000
        self.items: dict[str, dict[str, Any]] = {}
        self.collections: dict[str, dict[str, Any]] = {}
        self.deleted: dict[str, dict[str, int]] = {"items": {}, "collections": {}}
        self.keys: dict[str, dict[str, Any]] = {KEY: key_info()}
        self.requests: list[httpx.Request] = []
        self.injected: list[tuple[str, str, Any]] = []
        self.write_tokens: set[str] = set()
        self._added = 0
        self._new_key = 0
        self.versions_limit: int | None = None   # page `format=versions` answers (the real API sends all keys)

    # --- library edits ("the user did this in Zotero") -------------------------------------------
    def _bump(self) -> int:
        self.version += 1
        return self.version

    def add_collection(self, key: str, name: str, parent: str | None = None) -> None:
        self.collections[key] = collection_json(key, self._bump(), name, parent)

    def delete_collection(self, key: str) -> None:
        del self.collections[key]
        self.deleted["collections"][key] = self._bump()

    def add_item(self, key: str, data: dict[str, Any], *, parsed_date: str | None = None,
                 bibtex: str | None = None) -> None:
        self._added += 1
        added = f"2026-01-{1 + self._added // 1440:02d}T{(self._added // 60) % 24:02d}:{self._added % 60:02d}:00Z"
        self.items[key] = item_json(key, self._bump(), data, added=added, parsed_date=parsed_date, bibtex=bibtex)

    def update_item(self, key: str, **data: Any) -> None:
        it = self.items[key]
        it["data"].update(data)
        it["version"] = it["data"]["version"] = self._bump()

    def trash_item(self, key: str) -> None:
        self.update_item(key, deleted=1)

    def delete_item(self, key: str) -> None:
        del self.items[key]
        self.deleted["items"][key] = self._bump()

    def inject(self, method: str, path_suffix: str, response: httpx.Response | Callable[[httpx.Request], httpx.Response]) -> None:
        """Answer the next `method` request whose path ends with `path_suffix` with `response`."""
        self.injected.append((method, path_suffix, response))

    # --- request log helpers --------------------------------------------------------------------
    def calls(self, method: str | None = None, path_re: str = "") -> list[httpx.Request]:
        return [
            r for r in self.requests
            if (method is None or r.method == method) and re.search(path_re, r.url.path)
        ]

    # --- respx side effect ----------------------------------------------------------------------
    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        return {"Last-Modified-Version": str(self.version), **(extra or {})}

    def _page(self, objs: list[dict[str, Any]], q: httpx.QueryParams, *, bibtex: bool = False) -> httpx.Response:
        if q.get("sort") == "dateAdded":
            objs = sorted(objs, key=lambda o: o["data"].get("dateAdded", ""), reverse=q.get("direction") == "desc")
        start, limit = int(q.get("start", 0)), min(int(q.get("limit", 25)), 100)
        page = []
        for o in objs[start:start + limit]:
            o = {k: v for k, v in o.items() if k != "_bibtex"}
            if bibtex and "_bibtex" in self.items.get(o["key"], {}):
                o["bibtex"] = self.items[o["key"]]["_bibtex"]
            page.append(o)
        return httpx.Response(200, json=page, headers=self._headers({"Total-Results": str(len(objs))}))

    def _versions(self, objs: list[dict[str, Any]], q: httpx.QueryParams) -> httpx.Response:
        body = {o["key"]: o["version"] for o in objs}
        if self.versions_limit:
            start = int(q.get("start", 0))
            limit = min(int(q.get("limit", self.versions_limit)), self.versions_limit)
            body = dict(list(body.items())[start:start + limit])
        return httpx.Response(200, json=body, headers=self._headers({"Total-Results": str(len(objs))}))

    @staticmethod
    def _types(q: httpx.QueryParams) -> set[str] | None:
        """`itemType=a || b` (OR), or None for no filter."""
        raw = q.get("itemType")
        return {t.strip() for t in raw.split("||")} if raw else None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers.get("Zotero-API-Version") == "3"
        for i, (method, suffix, resp) in enumerate(self.injected):
            if request.method == method and request.url.path.endswith(suffix):
                self.injected.pop(i)
                return resp(request) if callable(resp) else resp
        return self.respond(request)

    def respond(self, request: httpx.Request) -> httpx.Response:
        """The fake's own answer to `request` (no recording, no injected responses)."""
        path, q = request.url.path, request.url.params
        if path.startswith("/keys/"):
            info = self.keys.get(path.split("/")[2])
            return httpx.Response(200, json=info) if info else httpx.Response(404, text="Key not found")
        info = self.keys.get(request.headers.get("Zotero-API-Key", ""))
        if info is None:
            return httpx.Response(403, text="Forbidden")
        prefix = f"/users/{UID}"
        assert path.startswith(prefix), path
        sub = path[len(prefix):]
        if request.method in ("POST", "PATCH", "PUT", "DELETE") and not info["access"]["user"].get("write"):
            return httpx.Response(403, text="Write access denied")
        since = int(q.get("since", 0))
        if sub == "/collections" and request.method == "GET":
            objs = [c for c in self.collections.values() if c["version"] > since]
            if q.get("collectionKey"):
                wanted = q["collectionKey"].split(",")
                assert len(wanted) <= 50
                objs = [c for c in objs if c["key"] in wanted]
            return self._versions(objs, q) if q.get("format") == "versions" else self._page(objs, q)
        if sub == "/items" and request.method == "GET" and not q.get("itemKey"):
            # the child pass: every item (top-level or not) of the given types, as versions
            assert q.get("format") == "versions" and q.get("itemType"), "the sync fetches items by key"
            types = self._types(q)
            objs = [
                it for it in self.items.values()
                if it["version"] > since and not it["data"].get("deleted") and it["data"].get("itemType") in types
            ]
            return self._versions(objs, q)
        if sub == "/items" and request.method == "GET":
            wanted = q["itemKey"].split(",")
            assert len(wanted) <= 50
            objs = [
                self.items[k] for k in wanted
                if k in self.items and (q.get("includeTrashed") == "1" or not self.items[k]["data"].get("deleted"))
            ]
            return self._page(objs, q, bibtex="bibtex" in (q.get("include") or ""))
        if sub == "/items/top" and request.method == "GET":
            objs = [
                it for it in self.items.values()
                if it["version"] > since and not it["data"].get("deleted") and not it["data"].get("parentItem")
            ]
            if q.get("format") == "versions":
                return self._versions(objs, q)
            if q.get("q"):  # quick search (titleCreatorYear): every word in the title
                words = q["q"].lower().split()
                objs = [it for it in objs if all(w in it["data"].get("title", "").lower() for w in words)]
            return self._page(objs, q, bibtex="bibtex" in (q.get("include") or ""))
        if sub == "/items/trash":
            assert q.get("format") == "versions"
            types = self._types(q)
            body = {
                k: it["version"] for k, it in self.items.items()
                if it["data"].get("deleted") and it["version"] > since
                and (types is None or it["data"].get("itemType") in types)
            }
            return httpx.Response(200, json=body, headers=self._headers())
        if sub == "/deleted":
            assert "since" in q
            body = {
                "collections": [k for k, v in self.deleted["collections"].items() if v > since],
                "items": [k for k, v in self.deleted["items"].items() if v > since],
                "searches": [], "tags": [], "settings": [],
            }
            return httpx.Response(200, json=body, headers=self._headers())
        if sub in ("/items", "/collections") and request.method == "POST":
            return self._create(request, sub[1:])
        m = re.fullmatch(r"/items/([A-Z0-9]{8})", sub)
        if m:
            it = self.items.get(m.group(1))
            if it is None:
                return httpx.Response(404, text="Not found")
            if request.method == "GET":
                return httpx.Response(200, json={k: v for k, v in it.items() if k != "_bibtex"},
                                      headers={"Last-Modified-Version": str(it["version"])})
            if request.method == "PATCH":
                if request.headers.get("If-Unmodified-Since-Version") != str(it["version"]):
                    return httpx.Response(412, text=f"Item has been modified since specified version (expected {it['version']})")
                self.update_item(m.group(1), **json.loads(request.content))
                return httpx.Response(204, headers={"Last-Modified-Version": str(self.version)})
        raise AssertionError(f"unexpected Zotero request {request.method} {request.url}")

    def _create(self, request: httpx.Request, kind: str) -> httpx.Response:
        token = request.headers.get("Zotero-Write-Token")
        if token:
            if token in self.write_tokens:
                return httpx.Response(412, text="Write token already used")
            self.write_tokens.add(token)
        body = json.loads(request.content)
        assert isinstance(body, list) and len(body) == 1
        obj = body[0]
        if kind == "items" and not obj.get("itemType"):
            return httpx.Response(200, json={"successful": {}, "success": {}, "unchanged": {},
                                             "failed": {"0": {"key": "", "code": 400, "message": "'itemType' property not provided"}}})
        self._new_key += 1
        key = f"NEW{self._new_key:05d}"
        if kind == "items":
            self.add_item(key, obj)
            made = {k: v for k, v in self.items[key].items() if k != "_bibtex"}
        else:
            self.add_collection(key, obj["name"], obj.get("parentCollection") or None)
            made = self.collections[key]
        return httpx.Response(
            200, json={"successful": {"0": made}, "success": {"0": key}, "unchanged": {}, "failed": {}},
            headers=self._headers(),
        )


# ------------------------------------------------------------------------------------------------
# DB helpers
# ------------------------------------------------------------------------------------------------
def set_connected(*, write: bool = True, default_status: str = "to_read", library_version: int | None = None) -> None:
    config.write_secret("zotero_api_key", KEY)
    db.set_kv("zotero", {
        "user_id": UID, "username": USERNAME, "can_write": write, "default_status": default_status,
        "library_version": library_version, "last_error": None, "auth_error": False,
    })


def make_project(name: str, collection_key: str | None = None) -> int:
    now = db.now_iso()
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    cur = db.conn().execute(
        "INSERT INTO projects(name, slug, description, status, use_in_brief, created_at, updated_at, "
        "zotero_collection_key) VALUES (?, ?, '', 'active', 1, ?, ?, ?)",
        (name, slug, now, now, collection_key),
    )
    return int(cur.lastrowid)


def add_project_paper(project_id: int, paper_id: str, role: str = "cite") -> None:
    db.conn().execute(
        "INSERT INTO project_papers(project_id, paper_id, role, note, added_at) VALUES (?, ?, ?, '', ?) "
        "ON CONFLICT(project_id, paper_id) DO UPDATE SET role = excluded.role",
        (project_id, paper_id, role, db.now_iso()),
    )


def project_papers(project_id: int) -> dict[str, str]:
    rows = db.conn().execute("SELECT paper_id, role FROM project_papers WHERE project_id = ?", (project_id,))
    return {r["paper_id"]: r["role"] for r in rows}


def outbox() -> list[dict[str, Any]]:
    return [dict(r) for r in db.conn().execute("SELECT * FROM zotero_outbox ORDER BY id")]


def mirror(item_key: str) -> dict[str, Any] | None:
    row = db.conn().execute("SELECT * FROM zotero_items WHERE item_key = ?", (item_key,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["collections"] = json.loads(d["collections"])
    return d
