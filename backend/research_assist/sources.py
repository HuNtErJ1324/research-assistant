"""Document sources (docs/SOURCES.md): Google Drive folders/files and git repositories (Overleaf, GitHub)
whose files are mirrored into `documents`, read-only here, by the `sources_sync` job.

Nothing is pulled unless the user added that folder/file/repository as a source.

Google Drive (drive.py, through the agent harness on the server and its Google Drive connector):
  a folder source lists everything under the folder (subfolders included); a file source is that one file.
  A file is (re)read only when it is new or its `modifiedTime` / title changed (several reads per agent
  run); documents of files gone from the listing are deleted. kind 'gdoc' (Google-native) or 'file',
  format 'text', url = Drive's viewUrl, modified_at = modifiedTime. At most MAX_DRIVE_FILES per source
  (the most recently modified). A file that can't be read is skipped (its previous copy is kept) and
  named in the source's last_error; the sync still counts as succeeded. Like git documents, each Drive
  document links the library papers it cites (arXiv ids/URLs, \\cite keys), re-checked every sync.

git:
  a shallow checkout in <data_dir>/sources/<id> (`git clone --depth 1`, then `git fetch --depth 1` +
  `git reset --hard FETCH_HEAD`). Tracked regular files matching the include globs (default *.tex,
  *.bib, *.md, *.txt; a glob without "/" matches the file name anywhere, one with "/" the whole path,
  `**` allowed), up to 1 MB, become documents: .tex → kind 'latex' format latex, .bib → 'latex'/bibtex,
  .md → 'file'/markdown, others 'file'/text. url: the GitHub blob URL at the synced commit, or the
  source's web page. Each document links the library papers it cites (documents.cited_papers), re-checked
  on every sync so papers added to the library later get linked. state = {commit, branch, include,
  files: {path: blob sha}}: a file is re-read only when its blob changed; an unchanged commit (with the
  same branch and include globs) skips the file pass entirely.

  Credentials never go on a command line, into the checkout's config or into the database: git asks a
  throwaway GIT_ASKPASS helper that prints the token from its environment. github.com uses user
  `x-access-token` with the source's own token, else the app's GitHub connection / the server's
  `gh auth token`; other hosts (Overleaf) use user `git` with the source's token (secret
  `doc_source_<id>_token`). The user's global git config (credential helpers, url rewrites, hooks) is
  ignored. Tokens are scrubbed from every error message and log line.

A source that fails records last_status 'failed' and last_error, and never stops the others.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from . import db, documents, drive, jobs, passages, projects
from .config import get_config, read_secret, write_secret
from .models import DocSource, DocSourceCreate, DocSourcePatch, ProjectRef

log = logging.getLogger(__name__)

Progress = Callable[[str], None]

MAX_DRIVE_FILES = 500
DRIVE_READ_BATCH = 8
DRIVE_SYNC_TIMEOUT_S = 300.0         # per agent run in the job
DRIVE_CREATE_TIMEOUT_S = 90.0        # metadata lookup while the user waits on POST /api/sources
INTERACTIVE_SLOT_WAIT_S = 20.0       # same as alphaxiv.INTERACTIVE_SLOT_WAIT_S

MAX_GIT_FILES = 500
MAX_FILE_BYTES = 1_000_000
DEFAULT_INCLUDE = ["*.tex", "*.bib", "*.md", "*.txt"]
MAX_INCLUDE_GLOBS = 50
GIT_NET_TIMEOUT_S = 300
GIT_LOCAL_TIMEOUT_S = 60

# Tests only: accept file:// git URLs (local repositories). Never set in the server.
ALLOW_FILE_URLS = False

_LATEX_EXT = {".tex", ".ltx", ".sty", ".cls"}
_MARKDOWN_EXT = {".md", ".markdown"}
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/+-]{0,199}$")
_TOKENISH_USER = re.compile(r"^(?:gh[pousr]_|github_pat_|glpat-|olp_)|^[A-Za-z0-9_-]{30,}$")
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s]+@")


class SourceExists(ValueError):
    """A source with this Drive id / git URL already exists."""


class SourceSyncError(RuntimeError):
    """A source could not be synced (message is safe to show: no tokens)."""


def _secret_key(source_id: int) -> str:
    return f"doc_source_{source_id}_token"


def checkout_dir(source_id: int) -> Path:
    return get_config().data_dir / "sources" / str(int(source_id))


def _scrub(text: str, secrets: Iterable[str | None] = ()) -> str:
    """Remove tokens (and any user:password@ in URLs) from a message."""
    for s in secrets:
        if s and len(s) >= 4:
            text = text.replace(s, "***")
    return _URL_USERINFO.sub(r"\1", text)


# ------------------------------------------------------------------------------------------------
# Git URLs
# ------------------------------------------------------------------------------------------------
_CREDENTIALS_HELP = (
    "the URL contains credentials; remove them from the URL and paste the token in the token field instead "
    "(it is kept in the server's secrets file, never in the database)"
)


def normalize_git_url(text: str) -> str:
    """The credential-free https clone URL for a git remote. GitHub remotes (https, `git@github.com:o/r`,
    `owner/repo`) become https://github.com/<owner>/<repo>.git.

    Raises ValueError (user-facing, never echoing the input) for anything else, including a URL that
    carries a password or token.
    """
    s = (text or "").strip().strip("<>\"'`")
    if not s:
        raise ValueError("give the repository's https URL")
    if m := re.match(r"^[\w.-]+@github\.com:(.+)$", s, re.IGNORECASE):
        s = "https://github.com/" + m.group(1)
    if "://" not in s:
        if re.match(r"^[\w.-]+@[\w.-]+:", s):
            raise ValueError("SSH remotes aren't supported; give the repository's https URL")
        try:
            return f"https://github.com/{projects.normalize_repo(s)}.git"
        except ValueError:
            raise ValueError("not a git URL: give the repository's https URL (or owner/repo for GitHub)") from None
    parts = urlsplit(s)
    scheme = parts.scheme.lower()
    if scheme == "file":
        if not ALLOW_FILE_URLS:
            raise ValueError("file:// URLs are not allowed; give the repository's https URL")
        return urlunsplit(("file", "", parts.path, "", ""))
    if scheme != "https":
        raise ValueError("only https:// git URLs are supported (not ssh, git or plain http)")
    try:
        host, port, user, password = parts.hostname, parts.port, parts.username, parts.password
    except ValueError:
        raise ValueError("not a valid URL") from None
    if password or (user and _TOKENISH_USER.search(user)):
        raise ValueError(_CREDENTIALS_HELP)
    if not host:
        raise ValueError("the URL has no host")
    path = re.sub(r"/+$", "", parts.path)
    if not path:
        raise ValueError("the URL has no repository path")
    if host in ("github.com", "www.github.com"):
        try:
            return f"https://github.com/{projects.normalize_repo('https://github.com' + path)}.git"
        except ValueError:
            raise ValueError("not a GitHub repository URL: give https://github.com/<owner>/<repo>") from None
    return urlunsplit(("https", host + (f":{port}" if port else ""), path, "", ""))


def _github_repo(ref: str) -> str | None:
    """"owner/repo" when the clone URL is on github.com."""
    parts = urlsplit(ref)
    if parts.scheme != "https" or (parts.hostname or "") != "github.com":
        return None
    path = parts.path.strip("/")
    return re.sub(r"\.git$", "", path) or None


def git_web_url(ref: str) -> str | None:
    """Browser page of a repository: GitHub, Overleaf project, or the clone URL without .git."""
    if repo := _github_repo(ref):
        return f"https://github.com/{repo}"
    parts = urlsplit(ref)
    if parts.scheme != "https":
        return None
    if parts.hostname == "git.overleaf.com":
        project = parts.path.strip("/").removesuffix(".git")
        return f"https://www.overleaf.com/project/{project}" if project else None
    return re.sub(r"\.git$", "", ref)


def _default_git_name(ref: str) -> str:
    if repo := _github_repo(ref):
        return repo
    parts = urlsplit(ref)
    last = parts.path.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git") or "repository"
    if parts.hostname == "git.overleaf.com":
        return f"Overleaf project {last}"
    return last


def git_file_url(ref: str, commit: str | None, path: str) -> str | None:
    """Link to a file: the GitHub blob at the commit, else the source's web page."""
    repo = _github_repo(ref)
    if repo and commit:
        return f"https://github.com/{repo}/blob/{commit}/{quote(path)}"
    return git_web_url(ref)


def _clean_branch(branch: str | None) -> str | None:
    b = (branch or "").strip()
    if not b:
        return None
    if (not _BRANCH_RE.match(b) or ".." in b or "//" in b or b.endswith(("/", ".lock", "."))
            or "@{" in b):
        raise ValueError("invalid branch name")
    return b


def _clean_include(globs: list[str] | None) -> list[str] | None:
    if globs is None:
        return None
    out: list[str] = []
    for g in globs:
        g = (g or "").strip()
        while g.startswith(("./", "/")):
            g = g[2:] if g.startswith("./") else g[1:]
        if not g:
            continue
        if len(g) > 200 or ".." in PurePosixPath(g).parts or "\x00" in g:
            raise ValueError(f"invalid include glob {g[:60]!r}")
        out.append(g)
    if len(out) > MAX_INCLUDE_GLOBS:
        raise ValueError(f"at most {MAX_INCLUDE_GLOBS} include globs")
    return list(dict.fromkeys(out)) or None


def _clean_token(token: str | None) -> str | None:
    t = (token or "").strip()
    if not t:
        return None
    if any(ch.isspace() or not ch.isprintable() for ch in t):
        raise ValueError("that doesn't look like a token (it contains spaces or control characters)")
    return t


def _included(path: str, globs: list[str]) -> bool:
    p = PurePosixPath(path)
    for g in globs:
        if "/" in g:
            if p.full_match(g):
                return True
        elif fnmatch.fnmatchcase(p.name, g):
            return True
    return False


def _git_kind(path: str) -> tuple[str, str]:
    """(document kind, format) for a repository file."""
    ext = PurePosixPath(path).suffix.lower()
    if ext == ".bib":
        return "latex", "bibtex"
    if ext in _LATEX_EXT:
        return "latex", "latex"
    if ext in _MARKDOWN_EXT:
        return "file", "markdown"
    return "file", "text"


# ------------------------------------------------------------------------------------------------
# CRUD
# ------------------------------------------------------------------------------------------------
_SELECT = (
    "SELECT s.*, p.name AS project_name, "
    "(SELECT count(*) FROM documents d WHERE d.source_id = s.id) AS document_count "
    "FROM doc_sources s LEFT JOIN projects p ON p.id = s.project_id"
)


def _web_url(kind: str, ref: str, options: dict[str, Any]) -> str | None:
    if kind == "gdrive":
        return drive.web_url(ref, drive.FOLDER_MIME if options.get("is_folder") else options.get("mime_type"))
    return git_web_url(ref)


def _to_model(r: sqlite3.Row) -> DocSource:
    options = db.loads(r["options"], {}) or {}
    return DocSource(
        id=r["id"], kind=r["kind"], ref=r["ref"], name=r["name"],
        url=_web_url(r["kind"], r["ref"], options),
        project=ProjectRef(id=r["project_id"], name=r["project_name"]) if r["project_id"] and r["project_name"] else None,
        options=options,
        enabled=bool(r["enabled"]),
        has_token=bool(read_secret(_secret_key(r["id"]))),
        document_count=int(r["document_count"] or 0),
        last_sync_at=r["last_sync_at"], last_status=r["last_status"], last_error=r["last_error"],
        created_at=r["created_at"],
    )


def list_sources() -> list[DocSource]:
    return [_to_model(r) for r in db.conn().execute(f"{_SELECT} ORDER BY s.created_at, s.id").fetchall()]


def get_source(source_id: int) -> DocSource | None:
    row = db.conn().execute(f"{_SELECT} WHERE s.id = ?", (source_id,)).fetchone()
    return _to_model(row) if row is not None else None


def require_source(source_id: int) -> DocSource:
    src = get_source(source_id)
    if src is None:
        raise LookupError(f"source not found: {source_id}")
    return src


def _check_project(project_id: int | None) -> None:
    if project_id is not None and db.conn().execute(
            "SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
        raise LookupError(f"project not found: {project_id}")


def _clean_name(name: str | None) -> str | None:
    n = " ".join((name or "").split())[:200]
    return n or None


def create_source(req: DocSourceCreate, *, slot_wait_s: float = INTERACTIVE_SLOT_WAIT_S) -> DocSource:
    """Add a source (it is not synced here; see submit).

    Raises ValueError (invalid input; SourceExists for a duplicate), LookupError (unknown project), and for
    Drive DriveBusy / DriveError when the metadata lookup through the agent harness could not run.
    """
    _check_project(req.project_id)
    token: str | None = None
    if req.kind == "gdrive":
        if (req.token or "").strip():
            raise ValueError("a token applies to git sources only; Drive is reached through the agent harness on "
                             "the server")
        file_id, hint = drive.parse_ref(req.ref)
        try:
            meta = drive.file_metadata(file_id, timeout_s=DRIVE_CREATE_TIMEOUT_S, slot_wait_s=slot_wait_s)
        except drive.DriveToolError as e:
            what = {"folder": "folder", "file": "file"}.get(hint or "", "file or folder")
            raise ValueError(
                f"Google Drive could not open that {what}: check the link, and that the Google account "
                f"connected to the agent harness on this server can open it ({e})"
            ) from None
        if meta.trashed:
            raise ValueError(f"{meta.title!r} is in the Drive trash")
        if not meta.is_folder and not meta.supported:
            raise ValueError(
                f"{meta.title!r} ({meta.mime_type or 'unknown type'}) can't be read as text; add a folder, or a "
                "Google Doc, Sheet or Slides, PDF, Word/Excel/PowerPoint, OpenDocument or text file"
            )
        ref = meta.id
        name = _clean_name(req.name) or _clean_name(meta.title) or ref
        options: dict[str, Any] = {"is_folder": meta.is_folder, "mime_type": meta.mime_type}
    else:
        ref = normalize_git_url(req.ref)
        options = {}
        if branch := _clean_branch(req.branch):
            options["branch"] = branch
        if include := _clean_include(req.include):
            options["include"] = include
        name = _clean_name(req.name) or _default_git_name(ref)
        token = _clean_token(req.token)
    try:
        cur = db.conn().execute(
            "INSERT INTO doc_sources(kind, ref, name, project_id, options, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (req.kind, ref, name, req.project_id, db.dumps(options), db.now_iso()),
        )
    except sqlite3.IntegrityError:
        existing = db.conn().execute("SELECT id, name FROM doc_sources WHERE kind = ? AND ref = ?",
                                     (req.kind, ref)).fetchone()
        if existing is None:
            raise
        raise SourceExists(f"already a source: {existing['name']!r} (id {existing['id']})") from None
    source_id = int(cur.lastrowid)
    if token:
        try:
            write_secret(_secret_key(source_id), token)
        except Exception:
            db.conn().execute("DELETE FROM doc_sources WHERE id = ?", (source_id,))
            raise
    log.info("added %s source %d (%s)", req.kind, source_id, name)
    return require_source(source_id)


def update_source(source_id: int, patch: DocSourcePatch) -> DocSource:
    """Rename, (re)assign or detach the project (explicit null), enable/disable; git: token ("" removes
    it), branch ("" = default branch), include ([] = default globs). Raises LookupError / ValueError."""
    row = db.conn().execute("SELECT * FROM doc_sources WHERE id = ?", (source_id,)).fetchone()
    if row is None:
        raise LookupError(f"source not found: {source_id}")
    options = db.loads(row["options"], {}) or {}
    updates: dict[str, Any] = {}
    if patch.name is not None:
        name = _clean_name(patch.name)
        if not name:
            raise ValueError("name must not be empty")
        updates["name"] = name
    if "project_id" in patch.model_fields_set and patch.project_id != row["project_id"]:
        _check_project(patch.project_id)
        updates["project_id"] = patch.project_id
    if patch.enabled is not None:
        updates["enabled"] = int(patch.enabled)
    token_change: tuple[bool, str | None] = (False, None)
    if row["kind"] == "git":
        new_opts = dict(options)
        if patch.branch is not None:
            new_opts.pop("branch", None)
            if branch := _clean_branch(patch.branch):
                new_opts["branch"] = branch
        if patch.include is not None:
            new_opts.pop("include", None)
            if include := _clean_include(patch.include):
                new_opts["include"] = include
        if new_opts != options:
            updates["options"] = db.dumps(new_opts)
        if patch.token is not None:
            token_change = (True, _clean_token(patch.token))
    elif (patch.token or "").strip() or (patch.branch or "").strip() or patch.include:
        raise ValueError("token, branch and include apply to git sources only")
    if updates:
        with db.transaction() as c:
            c.execute(f"UPDATE doc_sources SET {', '.join(f'{k} = ?' for k in updates)} WHERE id = ?",
                      (*updates.values(), source_id))
            if "project_id" in updates:
                c.execute("UPDATE documents SET project_id = ? WHERE source_id = ?", (updates["project_id"], source_id))
    if token_change[0]:
        write_secret(_secret_key(source_id), token_change[1])
    return require_source(source_id)


def remove_tree(path: Path) -> None:
    """Delete a directory tree, best effort. git marks its object files read-only, which Windows refuses to
    delete: such files are made writable and deleted again."""
    def retry(func: Callable[[str], object], name: str, _exc: BaseException) -> None:
        try:
            os.chmod(name, stat.S_IWRITE)
            func(name)
        except OSError:
            pass

    shutil.rmtree(path, onexc=retry)


def delete_source(source_id: int) -> None:
    """Remove a source, its documents (cascade), its git checkout and its token."""
    cur = db.conn().execute("DELETE FROM doc_sources WHERE id = ?", (source_id,))
    if cur.rowcount == 0:
        raise LookupError(f"source not found: {source_id}")
    remove_tree(checkout_dir(source_id))
    write_secret(_secret_key(source_id), None)
    log.info("removed source %d", source_id)


# ------------------------------------------------------------------------------------------------
# Sync
# ------------------------------------------------------------------------------------------------
def _record(source_id: int, status: str, error: str | None, state: dict[str, Any] | None = None) -> None:
    db.conn().execute(
        "UPDATE doc_sources SET last_sync_at = ?, last_status = ?, last_error = ?, state = coalesce(?, state) "
        "WHERE id = ?",
        (db.now_iso(), status, error, db.dumps(state) if state is not None else None, source_id),
    )


def _existing(source_id: int) -> dict[str, sqlite3.Row]:
    rows = db.conn().execute(
        "SELECT id, external_id, title, modified_at, url FROM documents WHERE source_id = ?", (source_id,)
    ).fetchall()
    return {r["external_id"]: r for r in rows}


def _sync_gdrive(row: sqlite3.Row, progress: Progress) -> dict[str, Any]:
    source_id, name = int(row["id"]), row["name"]
    options = db.loads(row["options"], {}) or {}
    if options.get("is_folder"):
        progress(f"{name}: listing the Drive folder")
        listed = drive.list_folder(row["ref"], max_supported=MAX_DRIVE_FILES, timeout_s=DRIVE_SYNC_TIMEOUT_S)
    else:
        progress(f"{name}: checking the Drive file")
        listed = [drive.file_metadata(row["ref"], timeout_s=DRIVE_SYNC_TIMEOUT_S)]
    files = [f for f in listed if not f.is_folder and not f.trashed and f.supported]
    note: str | None = None
    if len(files) > MAX_DRIVE_FILES:
        note = f"only the {MAX_DRIVE_FILES} most recently modified of {len(files)} files are synced"
        log.info("Drive source %d: %s", source_id, note)
        files = files[:MAX_DRIVE_FILES]
    existing = _existing(source_id)
    todo = [f for f in files
            if (e := existing.get(f.id)) is None or e["modified_at"] != f.modified_time
            or e["title"] != (" ".join(f.title.split()) or f.id)]
    seen = {f.id for f in files}
    changed = 0
    errors: list[str] = []
    for start in range(0, len(todo), DRIVE_READ_BATCH):
        batch = todo[start:start + DRIVE_READ_BATCH]
        progress(f"{name}: reading files {start + 1}-{start + len(batch)} of {len(todo)}")
        texts = drive.read_files([f.id for f in batch], timeout_s=DRIVE_SYNC_TIMEOUT_S)
        for f in batch:
            text = texts.get(f.id)
            if not isinstance(text, str):
                errors.append(f"{f.title}: {text}")
                log.warning("Drive source %d: could not read %s (%s): %s", source_id, f.id, f.title, text)
                continue
            _, ch = documents.upsert_synced(
                kind=f.kind, source_id=source_id, external_id=f.id, title=f.title, body=text, format="text",
                url=f.url, project_id=row["project_id"], origin="gdrive", modified_at=f.modified_time,
            )
            changed += int(ch)
    deleted = documents.delete_synced(source_id, seen)
    _relink(source_id)                  # arXiv ids / links and \cite keys in drafts → library papers
    messages = []
    if errors:
        messages.append(f"{len(errors)} of {len(todo)} file(s) could not be read: " + "; ".join(errors[:5]))
    if note:
        messages.append(note)
    return {
        "files": len(files), "read": len(todo) - len(errors), "changed": changed, "deleted": deleted,
        "unreadable": len(errors), "note": " | ".join(messages)[:1000] or None,
        "state": {"files": len(files), "unreadable": len(errors)},
    }


# --- git -----------------------------------------------------------------------------------------
_ASKPASS_SCRIPT = """#!/bin/sh
[ -n "$RA_GIT_ASKPASS_PASSWORD" ] || exit 1
case "$1" in
  [Uu]sername*) printf '%s\\n' "$RA_GIT_ASKPASS_USER" ;;
  *) printf '%s\\n' "$RA_GIT_ASKPASS_PASSWORD" ;;
esac
"""
# Windows: git runs a batch file as GIT_ASKPASS. Delayed expansion prints the values without re-parsing them.
_ASKPASS_BATCH = """@echo off
setlocal EnableDelayedExpansion
if not defined RA_GIT_ASKPASS_PASSWORD exit /b 1
set "ra_prompt=%~1"
if /i "!ra_prompt:~0,8!"=="username" (
  echo(!RA_GIT_ASKPASS_USER!
) else (
  echo(!RA_GIT_ASKPASS_PASSWORD!
)
"""


@contextmanager
def _git_env(username: str | None, password: str | None) -> Iterator[dict[str, str]]:
    """Environment for git: no prompts, no user/global config, and credentials only through a throwaway
    GIT_ASKPASS helper that prints them from this environment (never argv, never a file)."""
    tmp = Path(tempfile.mkdtemp(prefix="askpass-", dir=get_config().data_dir))
    try:
        if os.name == "nt":
            helper = tmp / "askpass.bat"
            helper.write_text(_ASKPASS_BATCH, encoding="utf-8")       # text mode writes CRLF, as cmd expects
        else:
            helper = tmp / "askpass.sh"
            helper.write_text(_ASKPASS_SCRIPT, encoding="utf-8")
        helper.chmod(0o700)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "SSH_ASKPASS"))}
        env.update({
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": str(helper),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_LFS_SKIP_SMUDGE": "1",
            "LC_ALL": "C",
            "RA_GIT_ASKPASS_USER": username or "",
            "RA_GIT_ASKPASS_PASSWORD": password or "",
        })
        yield env
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _git_argv(args: list[str]) -> list[str]:
    return ["git", "-c", "credential.helper=", "-c", "core.symlinks=false", "-c", f"core.hooksPath={os.devnull}",
            "-c", "core.fsmonitor=false", *args]


def _run_git(args: list[str], *, env: dict[str, str], cwd: Path | None = None, timeout: float,
             secrets: Iterable[str | None] = ()) -> str:
    """Run git; returns stdout. Raises SourceSyncError (scrubbed) on failure or timeout."""
    what = f"git {args[0]}"
    try:
        p = subprocess.run(_git_argv(args), cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, stdin=subprocess.DEVNULL, check=False)
    except subprocess.TimeoutExpired:
        raise SourceSyncError(f"{what} timed out after {timeout:.0f}s") from None
    except OSError as e:
        raise SourceSyncError(f"could not run git: {e}") from None
    if p.returncode != 0:
        err = " | ".join(line.strip() for line in (p.stderr or "").splitlines() if line.strip())
        err = _scrub(err, secrets)[-600:]
        if re.search(r"authentication failed|could not read (username|password)|terminal prompts disabled|"
                     r"invalid username or password|access denied|403", err, re.IGNORECASE):
            raise SourceSyncError(f"{what}: authentication failed ({err})")
        raise SourceSyncError(f"{what} failed: {err or f'exit {p.returncode}'}")
    return p.stdout


def _git_credentials(row: sqlite3.Row) -> tuple[str | None, str | None]:
    """(username, token) git should answer with if the remote asks."""
    token = read_secret(_secret_key(row["id"]))
    if _github_repo(row["ref"]):
        if not token:
            try:
                from . import github

                token = (github.get_token() if github.is_connected() else None) or github._gh_token()
            except Exception as e:  # noqa: BLE001 - no token: public repositories still clone
                log.info("no GitHub token for source %s: %s", row["id"], type(e).__name__)
                token = None
        return ("x-access-token", token) if token else (None, None)
    return ("git", token) if token else (None, None)


def _auth_hint(row: sqlite3.Row, has_token: bool) -> str:
    if _github_repo(row["ref"]):
        return ("the token was rejected or can't see this repository" if has_token else
                "for a private repository sign in the server's gh CLI (`gh auth login`), connect GitHub in "
                "Settings, or add a token to this source")
    if urlsplit(row["ref"]).hostname == "git.overleaf.com":
        return ("the Overleaf git token was rejected" if has_token else
                "add your Overleaf git token to this source (Overleaf → Account settings → Git integration)")
    return "the token was rejected" if has_token else "add a token to this source"


def _checkout(row: sqlite3.Row, branch: str | None, env: dict[str, str], secrets: list[str | None],
              progress: Progress) -> Path:
    dest = checkout_dir(row["id"])
    name = row["name"]
    if (dest / ".git").is_dir():
        progress(f"{name}: fetching")
        try:
            _run_git(["fetch", "--depth", "1", "--no-tags", "origin", branch or "HEAD"], env=env, cwd=dest,
                     timeout=GIT_NET_TIMEOUT_S, secrets=secrets)
            _run_git(["reset", "--hard", "--quiet", "FETCH_HEAD"], env=env, cwd=dest, timeout=GIT_LOCAL_TIMEOUT_S,
                     secrets=secrets)
            return dest
        except SourceSyncError as e:
            if "authentication failed" in str(e):
                raise
            log.warning("source %s: fetch into the checkout failed (%s); cloning again", row["id"], e)
    remove_tree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    progress(f"{name}: cloning")
    _run_git(["clone", "--depth", "1", "--no-tags", *([f"--branch={branch}"] if branch else []), "--",
              row["ref"], str(dest)], env=env, timeout=GIT_NET_TIMEOUT_S, secrets=secrets)
    return dest


def _ls_files(dest: Path, env: dict[str, str]) -> list[tuple[str, str]]:
    """Tracked regular files: [(path, blob sha)] (symlinks and submodules left out)."""
    out = _run_git(["ls-files", "-s", "-z"], env=env, cwd=dest, timeout=GIT_LOCAL_TIMEOUT_S)
    files = []
    for entry in out.split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, sha, *_ = meta.split()
        if mode in ("100644", "100755"):
            files.append((path, sha))
    return files


def _read_text(dest: Path, path: str) -> str | None:
    """The file's text, or None when it isn't a regular file inside the checkout, is too big or binary."""
    full = dest / path
    try:
        st = os.lstat(full)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
            return None
        if dest.resolve() not in full.resolve().parents:
            return None
        data = full.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8192]:
        return None
    return data.decode("utf-8", errors="replace")


def _relink(source_id: int) -> None:
    """Re-check the library papers each document cites (papers may have been added since)."""
    rows = db.conn().execute("SELECT id, body, format FROM documents WHERE source_id = ?", (source_id,)).fetchall()
    for r in rows:
        documents.set_papers(r["id"], documents.cited_papers(r["body"] or "", r["format"]), "cites")


def _sync_git(row: sqlite3.Row, progress: Progress) -> dict[str, Any]:
    source_id, name = int(row["id"]), row["name"]
    options = db.loads(row["options"], {}) or {}
    state = db.loads(row["state"], {}) or {}
    branch = options.get("branch")
    include = options.get("include") or DEFAULT_INCLUDE
    username, token = _git_credentials(row)
    secrets = [token, read_secret(_secret_key(source_id))]
    with _git_env(username, token) as env:
        try:
            dest = _checkout(row, branch, env, secrets, progress)
        except SourceSyncError as e:
            if "authentication failed" in str(e):
                raise SourceSyncError(f"{e}; {_auth_hint(row, bool(token))}") from None
            raise
        commit = _run_git(["rev-parse", "HEAD"], env=env, cwd=dest, timeout=GIT_LOCAL_TIMEOUT_S).strip()
        committed_at = _run_git(["log", "-1", "--format=%cI", "HEAD"], env=env, cwd=dest,
                                timeout=GIT_LOCAL_TIMEOUT_S).strip() or None
        new_state: dict[str, Any] = {"commit": commit, "branch": branch, "include": include}
        if (state.get("commit") == commit and state.get("include") == include and state.get("branch") == branch
                and isinstance(state.get("files"), dict)):
            _relink(source_id)
            return {"commit": commit, "files": len(state["files"]), "changed": 0, "deleted": 0, "unchanged": True,
                    "state": {**new_state, "files": state["files"]}}
        progress(f"{name}: reading files at {commit[:10]}")
        matched = sorted((p, sha) for p, sha in _ls_files(dest, env) if _included(p, include))
    note = None
    if len(matched) > MAX_GIT_FILES:
        note = f"only the first {MAX_GIT_FILES} of {len(matched)} matching files are synced"
        log.info("git source %d: %s", source_id, note)
        matched = matched[:MAX_GIT_FILES]
    prev_files = state.get("files") if isinstance(state.get("files"), dict) else {}
    existing = _existing(source_id)
    files: dict[str, str] = {}
    changed = skipped = 0
    for path, sha in matched:
        if prev_files.get(path) == sha and path in existing:
            files[path] = sha
            continue
        text = _read_text(dest, path)
        if text is None:
            skipped += 1
            continue
        files[path] = sha
        kind, fmt = _git_kind(path)
        _, ch = documents.upsert_synced(
            kind=kind, source_id=source_id, external_id=path, title=path, body=text, format=fmt,
            url=git_file_url(row["ref"], commit, path), project_id=row["project_id"], origin="git",
            modified_at=committed_at,
        )
        changed += int(ch)
    deleted = documents.delete_synced(source_id, set(files))
    _relink(source_id)
    return {"commit": commit, "files": len(files), "changed": changed, "deleted": deleted, "skipped": skipped,
            "note": note, "state": {**new_state, "files": files}}


def sync_source(source_id: int, progress: Progress | None = None) -> dict[str, Any]:
    """Sync one source now; records last_sync_at / last_status / last_error on it.

    Never raises for a sync failure (the result has status 'failed' and the scrubbed error); raises
    LookupError for an unknown source.
    """
    row = db.conn().execute("SELECT * FROM doc_sources WHERE id = ?", (source_id,)).fetchone()
    if row is None:
        raise LookupError(f"source not found: {source_id}")
    say = progress or (lambda _m: None)
    result: dict[str, Any] = {"source_id": source_id, "name": row["name"], "kind": row["kind"]}
    try:
        out = _sync_gdrive(row, say) if row["kind"] == "gdrive" else _sync_git(row, say)
    except Exception as e:  # noqa: BLE001 - one source's failure is recorded and never stops the others
        secrets = [read_secret(_secret_key(source_id))]
        msg = _scrub(str(e) or type(e).__name__, secrets)[:1000]
        if not isinstance(e, (SourceSyncError, drive.DriveError, ValueError, LookupError)):
            msg = f"{type(e).__name__}: {msg}"
        log.warning("source %d (%s) sync failed: %s", source_id, row["name"], msg)
        try:
            _record(source_id, "failed", msg)
        except sqlite3.Error:
            pass
        return {**result, "status": "failed", "error": msg}
    state = out.pop("state", None)
    if db.conn().execute("SELECT 1 FROM doc_sources WHERE id = ?", (source_id,)).fetchone() is None:
        remove_tree(checkout_dir(source_id))   # removed while it synced
        return {**result, **out, "status": "removed"}
    _record(source_id, "succeeded", out.get("note"), state)
    if out.get("changed"):
        passages.submit_embed()
    log.info("source %d (%s) synced: %s", source_id, row["name"],
             {k: v for k, v in out.items() if k in ("files", "changed", "deleted", "commit")})
    return {**result, **out, "status": "succeeded"}


@jobs.job("sources_sync", "Pull documents from Google Drive and git sources")
def run_sources_sync(ctx: jobs.JobContext) -> dict[str, Any]:
    """Sync one source (args {source_id}) or every enabled one."""
    sid = ctx.args.get("source_id")
    if sid is not None:
        ids = [int(sid)]
        require_source(ids[0])
    else:
        ids = [r["id"] for r in db.conn().execute("SELECT id FROM doc_sources WHERE enabled = 1 ORDER BY id")]
    results: list[dict[str, Any]] = []
    for i, source_id in enumerate(ids, 1):
        prefix = f"[{i}/{len(ids)}] " if len(ids) > 1 else ""
        try:
            res = sync_source(source_id, lambda m, p=prefix: ctx.progress(p + m))
        except LookupError:
            continue   # removed meanwhile
        results.append(res)
        if res["status"] == "failed":
            ctx.log(f"{res['name']}: failed: {res['error']}")
        elif res["status"] == "succeeded":
            ctx.log(f"{res['name']}: {res.get('files', 0)} file(s), {res.get('changed', 0)} changed, "
                    f"{res.get('deleted', 0)} removed")
    failed = [r for r in results if r["status"] == "failed"]
    if results and len(failed) == len(results):
        raise SourceSyncError("; ".join(f"{r['name']}: {r['error']}" for r in failed)[:2000])
    return {
        "sources": len(results),
        "failed": len(failed),
        "changed": sum(int(r.get("changed") or 0) for r in results),
        "deleted": sum(int(r.get("deleted") or 0) for r in results),
        "results": [{k: v for k, v in r.items() if k in ("source_id", "name", "status", "error", "files",
                                                          "changed", "deleted", "commit")} for r in results],
    }


def submit(source_id: int | None = None, *, trigger: str = "manual") -> int | None:
    """Queue `sources_sync` for one source (or all enabled ones). Never raises; returns the job id."""
    try:
        return jobs.submit("sources_sync", {"source_id": int(source_id)} if source_id is not None else {},
                           trigger=trigger)
    except Exception as e:  # noqa: BLE001
        log.warning("could not submit sources_sync: %s", e)
        return None
