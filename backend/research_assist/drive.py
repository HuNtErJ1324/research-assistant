"""Google Drive through the agent harness (headless `claude -p`) and its claude.ai Google Drive connector.

Same bridge pattern as alphaXiv (docs/ARCHITECTURE.md "Why `claude -p` for alphaXiv"): a cheap model is
told to make specific Drive tool calls (`mcp__claude_ai_Google_Drive__*`) with exact JSON arguments; the
app reads the raw tool results from the stream and checks every requested call was made with exactly the
requested arguments. Model-written text is never used as data. The relay prompt, argument matching and
call keys are alphaxiv's (`_relay_prompt`, `_match`, `_canon`, `_call_key`); only the tool prefix, the
connector check and the error types differ.

Privacy (docs/SOURCES.md): only folders/files the user added as a source are ever listed or read; the
whole Drive is never listed. Only read-only tools are allowed in the relay session.

Tools used and their observed results (JSON text):
  search_files       {query, excludeContentSnippets, pageSize, orderBy, pageToken?}
                     -> {"files": [<file>...], "nextPageToken"?: "..."}  (no token / no files = done)
  get_file_metadata  {fileId, excludeContentSnippets} -> <file>
  read_file_content  {fileId} -> a "natural language representation" of the file (opaque text)
  <file> = {"id", "title", "mimeType", "modifiedTime", "parentId", "trashed", "viewUrl", ...}

Errors:
  DriveError        base class (the bridge failed: unexpected output, a call the agent didn't make, ...)
  DriveUnavailable  the harness or its Google Drive connector can't be used on this server (actionable message)
  DriveBusy         (a DriveUnavailable) every agent slot stayed taken; retry shortly
  DriveToolError    a Drive tool itself returned an error (file not found, no access, ...)
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import claude_cli, db
from .alphaxiv import _call_key, _canon, _match, _relay_prompt
from .claude_cli import ToolCall

log = logging.getLogger(__name__)

PREFIX = "mcp__claude_ai_Google_Drive__"
FOLDER_MIME = "application/vnd.google-apps.folder"
GOOGLE_NATIVE_PREFIX = "application/vnd.google-apps."

# Readable as text through read_file_content (folders, images, video, shortcuts, forms... are skipped).
SUPPORTED_MIME = frozenset({
    "application/vnd.google-apps.document",
    "application/vnd.google-apps.presentation",
    "application/vnd.google-apps.spreadsheet",
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.oasis.opendocument.text",
    "application/vnd.oasis.opendocument.spreadsheet",
    "application/vnd.oasis.opendocument.presentation",
})

PAGE_SIZE = 100
MAX_PAGES = 30                 # safety stop for runaway pagination (3000 entries)
DEFAULT_TIMEOUT_S = 300.0

CONNECTOR_HELP = (
    "Google Drive connector unavailable to the agent harness on this server: run `claude` (Claude Code, "
    "the harness) once on the server as the user that runs Research Assist (in Docker: `docker compose "
    "exec -it research-assist claude`), sign in with the claude.ai account that has the Google Drive "
    "connector enabled (claude.ai → Settings → Connectors → Google Drive), then retry"
)

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,200}$")
_FOLDER_PATH = re.compile(r"/folders/([A-Za-z0-9_-]{10,200})")
_FILE_PATH = re.compile(r"/(?:document|spreadsheets|presentation|file|drawings|forms)/(?:u/\d+/)?d/(?:e/)?([A-Za-z0-9_-]{10,200})")


class DriveError(RuntimeError):
    """A Google Drive operation through the agent harness failed."""


class DriveUnavailable(DriveError):
    """The harness or its Google Drive connector can't be used on this server."""


class DriveBusy(DriveUnavailable):
    """The agent is busy with other runs (every slot stayed taken); retry shortly."""


class DriveToolError(DriveError):
    """A Drive tool returned an error (file not found, no access, ...)."""


@dataclass
class DriveFile:
    id: str
    title: str
    mime_type: str
    modified_time: str | None = None
    view_url: str | None = None
    parent_id: str | None = None
    trashed: bool = False

    @property
    def is_folder(self) -> bool:
        return self.mime_type == FOLDER_MIME

    @property
    def supported(self) -> bool:
        return is_supported(self.mime_type)

    @property
    def kind(self) -> str:
        """Document kind: 'gdoc' for Google-native files (Docs, Sheets, Slides), else 'file'."""
        return "gdoc" if self.mime_type.startswith(GOOGLE_NATIVE_PREFIX) else "file"

    @property
    def url(self) -> str:
        return self.view_url or web_url(self.id, self.mime_type)


def tool(short_name: str) -> str:
    return short_name if short_name.startswith(PREFIX) else PREFIX + short_name


def is_supported(mime_type: str | None) -> bool:
    mime = (mime_type or "").lower()
    return mime in SUPPORTED_MIME or mime.startswith("text/")


def web_url(file_id: str, mime_type: str | None = None) -> str:
    """Browser URL of a Drive folder or file."""
    mime = mime_type or ""
    if mime == FOLDER_MIME:
        return f"https://drive.google.com/drive/folders/{file_id}"
    for native, path in (("document", "document"), ("spreadsheet", "spreadsheets"),
                         ("presentation", "presentation")):
        if mime == GOOGLE_NATIVE_PREFIX + native:
            return f"https://docs.google.com/{path}/d/{file_id}/edit"
    return f"https://drive.google.com/file/d/{file_id}/view"


def parse_ref(text: str) -> tuple[str, str | None]:
    """(file or folder id, kind hint 'folder' | 'file' | None) from a Drive/Docs URL or a bare id.

    Raises ValueError with a user-facing message for anything else.
    """
    s = (text or "").strip().strip("<>\"'`")
    if _ID_RE.match(s):
        return s, None
    parts = urlsplit(s if "://" in s else "https://" + s)
    host = (parts.hostname or "").lower()
    if host in ("drive.google.com", "docs.google.com"):
        if m := _FOLDER_PATH.search(parts.path):
            return m.group(1), "folder"
        if m := _FILE_PATH.search(parts.path):
            return m.group(1), "file"
        ids = parse_qs(parts.query).get("id") or []
        if ids and _ID_RE.match(ids[0]):
            return ids[0], None
    raise ValueError(
        "not a Google Drive link: paste the link of a Drive folder or file "
        "(https://drive.google.com/drive/folders/…, https://docs.google.com/document/d/…) or its id"
    )


# ------------------------------------------------------------------------------------------------
# Tool relay
# ------------------------------------------------------------------------------------------------
def _connected(run: claude_cli.ClaudeRun) -> bool | None:
    """Whether the Google Drive connector was available in a run (None if unknown)."""
    for name, status in run.mcp_status.items():
        n = name.lower().replace("_", " ")
        if "google drive" in n:
            return status in ("connected", "pending")
    return None


def _run_relay(
    calls: list[tuple[str, dict[str, Any]]], model: str, timeout_s: float, slot_wait_s: float | None,
    *, check_connector: bool,
) -> claude_cli.ClaudeRun:
    prompt = _relay_prompt(calls).replace("the alphaXiv tools", "the Google Drive tools")
    try:
        run = claude_cli.run_claude(
            prompt,
            model=model,
            allowed_tools=list(dict.fromkeys(n for n, _ in calls)),
            max_turns=4 + 2 * len(calls),
            timeout_s=timeout_s,
            slot_wait_s=slot_wait_s,
        )
    except claude_cli.ClaudeBusy as e:
        raise DriveBusy(f"{e} (Google Drive is reached through the agent harness)") from e
    except claude_cli.ClaudeError as e:
        raise DriveUnavailable(f"could not run the agent harness for Google Drive: {e}") from e
    log.info(
        "Drive relay: %d call(s) requested, %d made, ok=%s, %.1fs, $%.4f",
        len(calls), len(run.tool_calls), run.ok, (run.duration_ms or 0) / 1000, run.cost_usd or 0.0,
    )
    made = any(t.name.startswith(PREFIX) for t in run.tool_calls)
    if check_connector and not made and _connected(run) is not True:
        status = next((s for n, s in run.mcp_status.items() if "drive" in n.lower()), None)
        detail = f" (connector status: {status})" if status else ""
        if run.error:
            detail += f" (harness: {run.error[:300]})"
        raise DriveUnavailable(CONNECTOR_HELP + detail)
    return run


def call_tools(
    calls: list[tuple[str, dict[str, Any]]],
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    slot_wait_s: float | None = None,
    strict: bool = True,
    model: str | None = None,
) -> list[ToolCall]:
    """Make several Drive tool calls in ONE agent run; results are aligned with `calls`.

    Names may be short ("search_files") or full. Calls the agent didn't make with exactly the requested
    arguments are retried once in a new run; identical requests are made once. A result that is the
    CLI's "<persisted-output>" preview is an error, never data.

    strict=True raises DriveToolError when a tool returned an error and DriveError when a call is still
    missing; strict=False returns such entries with is_error=True and the error text as result_text.
    DriveUnavailable / DriveBusy are raised in both modes.
    """
    if not calls:
        return []
    model = model or db.get_settings().bridge_model
    requested = [(tool(n), dict(a)) for n, a in calls]
    unique: dict[str, tuple[str, dict[str, Any]]] = {}
    for n, a in requested:
        unique.setdefault(_call_key(n, a), (n, a))
    results: dict[str, ToolCall] = {}
    pending = list(unique)
    last_error: str | None = None
    made_calls = False
    for attempt in (1, 2):
        run = _run_relay([unique[k] for k in pending], model, timeout_s, slot_wait_s, check_connector=not made_calls)
        made_calls = made_calls or any(t.name.startswith(PREFIX) for t in run.tool_calls)
        used: set[str] = set()
        for key in pending:
            tc = _match(run.tool_calls, *unique[key], used)
            if tc is not None:
                results[key] = tc
                used.add(tc.id)
        for t in run.tool_calls:
            if t.name.startswith(PREFIX) and t.id not in used:
                log.warning("the agent made an unrequested/mismatched call %s %s", t.name, _canon(t.input)[:300])
        pending = [k for k in pending if k not in results]
        last_error = run.error
        if not pending:
            break
        if attempt == 1:
            log.warning("the agent missed %d of the requested Drive call(s); retrying them once", len(pending))

    out: list[ToolCall] = []
    for n, a in requested:
        short = n.removeprefix(PREFIX)
        tc = results.get(_call_key(n, a))
        if tc is not None and not tc.is_error and claude_cli.is_persisted_preview(tc.result_text):
            msg = f"Drive {short} result was too large: the agent passed on only a preview of it"
            if strict:
                raise DriveError(msg)
            tc = ToolCall(id=tc.id, name=n, input=a, result_text=msg, is_error=True)
        if tc is None:
            msg = f"the agent did not make the requested Drive call {short}"
            if last_error:
                msg += f" ({last_error[:300]})"
            if strict:
                raise DriveError(msg)
            tc = ToolCall(id="", name=n, input=a, result_text=msg, is_error=True)
        elif tc.is_error and strict:
            raise DriveToolError(f"Drive {short} failed: {(tc.result_text or 'unknown error').strip()[:500]}")
        out.append(tc)
    return out


# ------------------------------------------------------------------------------------------------
# Operations
# ------------------------------------------------------------------------------------------------
def _parse_json(text: str | None, what: str) -> dict[str, Any]:
    try:
        data = json.loads(text or "")
    except ValueError as e:
        raise DriveError(f"unexpected Drive {what} result (not JSON): {(text or '').strip()[:200]!r}") from e
    if not isinstance(data, dict):
        raise DriveError(f"unexpected Drive {what} result: {(text or '').strip()[:200]!r}")
    if data.get("error") and not (data.get("id") or data.get("files")):
        err = data["error"]
        msg = err.get("message") if isinstance(err, dict) else err
        raise DriveToolError(f"Drive {what} failed: {str(msg)[:500]}")
    return data


def _file_from(d: dict[str, Any]) -> DriveFile | None:
    if isinstance(d.get("file"), dict):  # tolerate a {"file": {...}} wrapper
        d = d["file"]
    fid = d.get("id") or d.get("fileId")
    if not isinstance(fid, str) or not fid:
        return None
    return DriveFile(
        id=fid,
        title=str(d.get("title") or d.get("name") or fid),
        mime_type=str(d.get("mimeType") or ""),
        modified_time=d.get("modifiedTime") or None,
        view_url=d.get("viewUrl") or d.get("webViewLink") or None,
        parent_id=d.get("parentId") or None,
        trashed=bool(d.get("trashed")),
    )


def list_folder(
    folder_id: str, *, max_supported: int | None = None, timeout_s: float = DEFAULT_TIMEOUT_S,
    slot_wait_s: float | None = None,
) -> list[DriveFile]:
    """Every non-trashed file anywhere under the folder (subfolders included), most recently modified first.

    One agent run per page of PAGE_SIZE. Stops early once `max_supported` readable files were seen.
    """
    if not _ID_RE.match(folder_id):
        raise ValueError(f"invalid Drive folder id {folder_id!r}")
    base = {
        "query": f"'{folder_id}' in ancestors and trashed = false",
        "excludeContentSnippets": True,
        "pageSize": PAGE_SIZE,
        "orderBy": "modifiedTime desc",
    }
    files: dict[str, DriveFile] = {}
    token: str | None = None
    for page in range(1, MAX_PAGES + 1):
        args = {**base, "pageToken": token} if token else dict(base)
        res = call_tools([("search_files", args)], timeout_s=timeout_s, slot_wait_s=slot_wait_s)[0]
        data = _parse_json(res.result_text, "search_files")
        batch = data.get("files") or []
        if not isinstance(batch, list):
            raise DriveError("unexpected Drive search_files result: no files list")
        for item in batch:
            f = _file_from(item) if isinstance(item, dict) else None
            if f is not None and not f.trashed:
                files.setdefault(f.id, f)   # pages may repeat entries
        token = data.get("nextPageToken") or None
        if not batch or not token:
            break
        if max_supported is not None and sum(f.supported for f in files.values()) >= max_supported:
            log.info("Drive folder %s: stopped listing after %d entries (cap reached)", folder_id, len(files))
            break
    else:
        log.warning("Drive folder %s: stopped listing after %d pages", folder_id, MAX_PAGES)
    return list(files.values())


def file_metadata(file_id: str, *, timeout_s: float = DEFAULT_TIMEOUT_S, slot_wait_s: float | None = None) -> DriveFile:
    """Metadata of one file or folder. Raises DriveToolError when Drive can't find/open it."""
    if not _ID_RE.match(file_id):
        raise ValueError(f"invalid Drive file id {file_id!r}")
    args = {"fileId": file_id, "excludeContentSnippets": True}
    res = call_tools([("get_file_metadata", args)], timeout_s=timeout_s, slot_wait_s=slot_wait_s)[0]
    f = _file_from(_parse_json(res.result_text, "get_file_metadata"))
    if f is None:
        raise DriveError(f"unexpected Drive get_file_metadata result: {(res.result_text or '').strip()[:200]!r}")
    return f


def content_text(raw: str) -> str:
    """The text of a read_file_content result: opaque text, unless it is JSON with an obvious text field."""
    s = raw.strip()
    if not s.startswith("{"):
        return raw
    try:
        data = json.loads(s)
    except ValueError:
        return raw
    if isinstance(data, dict):
        for key in ("content", "text", "body", "markdown", "fileContent"):
            v = data.get(key)
            if isinstance(v, str):
                return v
            if isinstance(v, list):
                parts = [p["text"] for p in v if isinstance(p, dict) and isinstance(p.get("text"), str)]
                if parts:
                    return "\n".join(parts)
    return raw


def read_files(
    file_ids: list[str], *, timeout_s: float = DEFAULT_TIMEOUT_S, slot_wait_s: float | None = None,
) -> dict[str, str | DriveToolError]:
    """Read several files in one agent run: {file id: text, or the DriveToolError for that file}.

    Raises DriveUnavailable / DriveBusy when the session itself can't run.
    """
    ids = list(dict.fromkeys(file_ids))
    for fid in ids:
        if not _ID_RE.match(fid):
            raise ValueError(f"invalid Drive file id {fid!r}")
    out: dict[str, str | DriveToolError] = {}
    calls = [("read_file_content", {"fileId": fid}) for fid in ids]
    for fid, tc in zip(ids, call_tools(calls, timeout_s=timeout_s, slot_wait_s=slot_wait_s, strict=False)):
        if tc.is_error:
            out[fid] = DriveToolError((tc.result_text or "unknown error").strip()[:500])
        else:
            out[fid] = content_text(tc.result_text or "")
    return out


def read_file(file_id: str, **kw: Any) -> str:
    """The text of one file. Raises DriveToolError when Drive can't read it."""
    res = read_files([file_id], **kw)[file_id]
    if isinstance(res, DriveToolError):
        raise res
    return res
