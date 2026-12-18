"""The made-up alphaXiv library behind the test fixtures, and the script that writes them.

    cd backend && uv run python tests/synthetic_library.py

Everything here is invented: generic folder names, random folder and upload ids, placeholder arXiv-style
paper ids with sample titles, and four fake private uploads. It keeps the shape of a real `list_library`
answer (the four default folders, a private-papers folder, custom folders, one of them shared, papers in
several folders, an alphaXiv-hosted paper without an arXiv id) so the sync tests run against realistic
data. The tests import the ids below, so each one is defined once.

Running the script rewrites, in tests/fixtures/:
  * list_library.json, list_library_membership.json, get_for_you_feed.json (from the data below);
  * stream_list_library.jsonl and stream_persisted_list_library.jsonl (the recorded `claude -p` framing
    with the synthetic library as the tool result; the persisted one adds a 600-paper folder so the result
    is over the CLI's ~70 KB limit and reaches the model only as a preview cut mid-string);
  * every stream_*.jsonl: session/message/tool/request ids, thinking signatures, timestamps, rate-limit
    telemetry and local paths are normalised, so a newly recorded stream can be dropped in and scrubbed.
It is idempotent: running it again changes nothing.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

FIXTURES = Path(__file__).parent / "fixtures"

# ------------------------------------------------------------------------------------------------
# Folders
# ------------------------------------------------------------------------------------------------
WTR = "bf7fcc94-ce84-479c-bfcf-a5b6b96df511"            # "Want to read"   (default-to-read)
READING = "7f908249-0f03-4af6-9a22-8c55ee7bd0ce"        # "Reading"        (default-reading)
DONE = "fe5cfcdd-87eb-486e-98c5-147f0819b3f6"           # "Completed"      (default-completed)
PUBLICATIONS = "4ba3528c-71f6-4674-aba4-433946d75928"   # "My publications" (default-publications)
PRIVATE_FOLDER = "e2d5a8e8-1697-4f7b-b088-9073c609884f" # "Private Papers" (private-papers)

# Custom folders, in listing order: (folder id, name, sharing, arXiv month of their papers, paper count).
FOUNDATION_MODELS = "20813bdf-3b00-49e6-bfde-6e06a0e3240f"
RL = "88310790-687a-4300-97c1-f89bdcdb24d6"
CUSTOM_FOLDERS: list[tuple[str, str, str, str, int]] = [
    (FOUNDATION_MODELS, "Foundation Models", "not_shared", "2610", 6),
    ("a672d216-a844-4f91-ae0f-2cd76bbc29c5", "Architectures", "not_shared", "2606", 6),
    ("bc56eca7-3845-4672-a776-5acc792a5070", "Datasets", "not_shared", "2605", 5),
    ("d2e847d7-e666-4da1-99d4-cec8ae5ca1ad", "Agents", "not_shared", "2609", 14),
    ("3ca7eafb-07fa-4200-b790-717a74fdde30", "Continual Learning", "not_shared", "2608", 13),
    ("61c5bd09-5aad-4aea-9c36-1196740f526e", "Distillation", "not_shared", "2607", 9),
    (RL, "Reinforcement Learning", "not_shared", "2604", 9),
    ("52b26249-a036-4f42-bbbc-1df0d3697258", "Scaling", "not_shared", "2603", 8),
    ("178a8fb1-83f0-4207-8738-97dd2c60bf4b", "Reading Group", "shared", "2602", 17),
]
RL_NAME = "Reinforcement Learning"
DATASETS_NAME = "Datasets"       # every paper in it is in no other folder
DATASETS_ONLY = "2605.10300"     # one of them
LARGE_FOLDER = "c70e31b5-4c14-47e7-82ea-74bb4d7e17f9"   # only in the persisted (>70 KB) listing
LARGE_FOLDER_NAME = "Large synthetic folder"
LARGE_FOLDER_SIZE = 600

# ------------------------------------------------------------------------------------------------
# Papers with a role in the tests
# ------------------------------------------------------------------------------------------------
WTR_AND_RL = "2604.10700"       # Want to read + "Reinforcement Learning" (first in both)
CUSTOM_ONLY = "2610.10100"      # only in "Foundation Models"
MEMBERSHIP_PAPER = "2610.10103" # the paper whose folders list_library_membership.json reports
WTR_ONLY = "2611.20001"         # only in Want to read
WTR_ONLY_B = "2611.20002"       # only in Want to read
WTR_VANISHES = "2611.20003"     # only in Want to read, sixth in it (past a 5-paper truncation)
HOSTED = "2606.sample-tech-report"  # public alphaXiv-hosted paper without an arXiv id, in two folders
HOSTED_TITLE = "A Sample Technical Report Hosted on alphaXiv"

# Private uploads (alphaXiv ids are UUIDs): (id, title, publication date).
PRIVATE_UPLOADS: list[tuple[str, str, str]] = [
    ("e4c4cb8c-b878-4db5-93f7-694cc18bd9c5", "Sample Private Upload: Draft Notes on Curriculum Learning", "2026-09-21"),
    ("31784554-0411-4795-a6b3-3c8aecef428d", "Sample Private Upload: Workshop Slides on Tool Use", "2026-09-01"),
    ("8483eaf6-dfea-4e13-b75e-6fc2ab86e766", "Sample Private Upload: Reading Notes on Sparse Autoencoders", "2025-07-16"),
    ("15d99600-da7f-4585-853e-e3c6ccb0ba45", "Sample Private Upload: Course Project Report", "2025-07-16"),
]
PRIVATE, PRIVATE_TITLE, PRIVATE_DATE = PRIVATE_UPLOADS[0]
PRIVATE_B = PRIVATE_UPLOADS[1][0]
PRIVATE_C = PRIVATE_UPLOADS[2][0]

# alphaXiv "For You" feed (get_for_you_feed.json and the recorded multi-tool stream).
FOR_YOU = ["2611.30001", "2611.30002", "2612.30003", "2612.30004", "2611.30005"]

# Sizes the sync tests assert.
N_FOLDERS = len(CUSTOM_FOLDERS) + 5   # 14
N_PAPERS = 113                       # distinct papers in the library (4 of them are in two folders)
N_DATASETS = 5


def _date(arxiv_id: str, j: int) -> str:
    """A publication date inside the paper id's month (YYMM.NNNNN)."""
    yymm = arxiv_id.split(".")[0]
    return f"20{yymm[:2]}-{yymm[2:]}-{1 + (j * 7) % 28:02d}"


def _paper(pid: str, title: str, date: str, ptype: str = "public") -> dict[str, Any]:
    return {"universal_paper_id": pid, "title": title, "type": ptype, "publication_date": date}


def _folder(folder_id: str, name: str, ftype: str, papers: list[dict[str, Any]], sharing: str = "not_shared",
            truncated: bool | None = False) -> dict[str, Any]:
    f: dict[str, Any] = {"folder_id": folder_id, "name": name, "type": ftype, "parent_id": None,
                         "sharing_status": sharing, "paper_count": len(papers), "papers": papers}
    if truncated is not None:
        f["papers_truncated"] = truncated
    return f


def library() -> dict[str, Any]:
    """The synthetic `list_library` answer (include_papers=True)."""
    folders = []
    by_name: dict[str, list[dict[str, Any]]] = {}
    for i, (fid, name, sharing, yymm, count) in enumerate(CUSTOM_FOLDERS):
        papers = [_paper(f"{yymm}.{10000 + 100 * (i + 1) + j:05d}", f"{name}: Sample Paper {j + 1}",
                         _date(yymm, j)) for j in range(count)]
        by_name[name] = papers
        folders.append(_folder(fid, name, "custom", papers, sharing))
    hosted = _paper(HOSTED, HOSTED_TITLE, "2026-06-04")
    by_name["Reading Group"][1] = hosted

    backlog = [_paper(f"2611.{20001 + j:05d}", f"Backlog: Sample Paper {j + 1}", _date("2611", j)) for j in range(21)]
    backlog.append(_paper("1406.4321", "An Older Sample Paper With a Four-Digit Id", "2014-06-16"))
    wtr = [by_name[RL_NAME][0], by_name["Distillation"][0], by_name["Continual Learning"][1],
           *backlog[:16], hosted, *backlog[16:]]
    folders += [
        _folder(WTR, "Want to read", "default-to-read", wtr),
        _folder(READING, "Reading", "default-reading", []),
        _folder(DONE, "Completed", "default-completed", []),
        _folder(PUBLICATIONS, "My publications", "default-publications", []),
        _folder(PRIVATE_FOLDER, "Private Papers", "private-papers",
                [_paper(pid, title, date, "private") for pid, title, date in PRIVATE_UPLOADS]),
    ]
    return {"folders": folders}


def large_library() -> dict[str, Any]:
    """The library plus a 600-paper folder: a listing over the CLI's ~70 KB persisted-output limit."""
    data = library()
    papers = [_paper(f"2601.{i:05d}", f"Synthetic paper number {i} about scaling large libraries", "2026-01-15")
              for i in range(LARGE_FOLDER_SIZE)]
    data["folders"].append(_folder(LARGE_FOLDER, LARGE_FOLDER_NAME, "custom", papers, truncated=None))
    return data


def membership() -> dict[str, Any]:
    """`list_library` with paper_ids_or_urls: folders without papers plus each paper's folders."""
    lib = library()
    folders = [{k: v for k, v in f.items() if k not in ("papers", "papers_truncated")} for f in lib["folders"]]
    in_folders = [{"folder_id": f["folder_id"], "name": f["name"], "type": f["type"]} for f in lib["folders"]
                  if any(p["universal_paper_id"] == MEMBERSHIP_PAPER for p in f["papers"])]
    return {"folders": folders, "paper_membership": [
        {"universal_paper_id": MEMBERSHIP_PAPER, "in_folders": in_folders},
        {"universal_paper_id": "2001.00001", "in_folders": []},
    ]}


def compact(data: Any) -> str:
    """JSON the way alphaXiv's tools return it."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


# ------------------------------------------------------------------------------------------------
# Recorded streams
# ------------------------------------------------------------------------------------------------
_EPOCH = datetime(2026, 1, 1)
_RATE_LIMIT_INFO = {"status": "allowed", "resetsAt": 1767243600, "rateLimitType": "five_hour",
                    "isUsingOverage": False}
_TOOL_RESULTS_DIR = "/home/user/.claude/projects/-home-user-research-assist-data-claude-workdir"


class _Ids:
    """Stable replacements for one file's ids, numbered in order of first appearance."""

    def __init__(self, n_file: int):
        self.session = f"00000000-0000-4000-8000-{n_file:012d}"
        self.maps: dict[str, dict[str, str]] = {}
        self.t0: datetime | None = None

    def get(self, kind: str, old: str) -> str:
        m = self.maps.setdefault(kind, {})
        if old not in m:
            n = len(m) + 1
            m[old] = {"toolu": f"toolu_{n:024d}", "msg": f"msg_{n:024d}", "req": f"req_{n:024d}",
                      "uuid": f"00000000-0000-4000-9000-{n:012d}"}[kind]
        return m[old]

    def time(self, value: str) -> str:
        t = datetime.strptime(value.rstrip("Z"), "%Y-%m-%dT%H:%M:%S.%f")
        if self.t0 is None:
            self.t0 = t
        new = _EPOCH + (t - self.t0)
        return new.strftime("%Y-%m-%dT%H:%M:%S.") + f"{new.microsecond // 1000:03d}Z"


def _scrub(o: Any, ids: _Ids) -> Any:
    """Normalise account- and run-specific values anywhere in an event."""
    if isinstance(o, list):
        return [_scrub(v, ids) for v in o]
    if not isinstance(o, dict):
        return o
    out: dict[str, Any] = {}
    for k, v in o.items():
        if k == "session_id" and isinstance(v, str):
            v = ids.session
        elif k == "uuid" and isinstance(v, str):
            v = ids.get("uuid", v)
        elif k == "request_id" and isinstance(v, str):
            v = ids.get("req", v)
        elif k == "id" and isinstance(v, str) and v.startswith("msg_"):
            v = ids.get("msg", v)
        elif k in ("id", "tool_use_id") and isinstance(v, str) and v.startswith("toolu_"):
            v = ids.get("toolu", v)
        elif k == "wire_tool_inputs" and isinstance(v, dict):
            v = {ids.get("toolu", t): _scrub(a, ids) for t, a in v.items()}
        elif k == "signature" and isinstance(v, str):
            v = ""
        elif k == "server_id" and isinstance(v, str):
            v = "mcpsrv_" + "0" * 24
        elif k == "rate_limit_info":
            v = dict(_RATE_LIMIT_INFO)
        elif k == "credential_expires_at":
            v = "2026-02-01T00:00:00.000Z"
        elif k in ("timestamp", "written_at") and isinstance(v, str):
            v = ids.time(v)
        else:
            v = _scrub(v, ids)
        out[k] = v
    return out


def _persisted_preview(raw: list[dict[str, Any]], ids: _Ids, tool_use_id: str) -> str:
    """What the CLI puts in a large tool result's place: the size, where it saved it, its first 2 KB."""
    full = json.dumps(raw, indent=2, ensure_ascii=False)
    return (f"<persisted-output>\nOutput too large ({len(full.encode()) / 1000:.1f}KB). Full output saved to: "
            f"{_TOOL_RESULTS_DIR}/{ids.session}/tool-results/{tool_use_id}.json\n\n"
            f"Preview (first 2KB):\n{full[:2000]}\n...\n</persisted-output>")


def _tool_names(events: list[dict[str, Any]]) -> dict[str, str]:
    """tool_use id -> tool name."""
    names = {}
    for ev in events:
        for b in (ev.get("message") or {}).get("content") or []:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                names[b["id"]] = b["name"]
    return names


def _set_result(ev: dict[str, Any], text: str, *, persisted: bool, ids: _Ids) -> None:
    """Make a user event's single tool result carry `text` (or a persisted preview of it)."""
    raw = [{"type": "text", "text": text}]
    block = ev["message"]["content"][0]
    block["content"] = _persisted_preview(raw, ids, block["tool_use_id"]) if persisted else raw
    ev["tool_use_result"] = raw


def _rewrite_stream(name: str, n_file: int, payloads: dict[str, tuple[str, bool]] | None = None) -> None:
    """Scrub fixtures/<name>; payloads maps a tool's short name to (new raw result, persisted?)."""
    path = FIXTURES / name
    lines = [x for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    ids = _Ids(n_file)
    events = [_scrub(json.loads(x), ids) for x in lines]
    names = _tool_names(events)
    replace: dict[str, str] = {}
    for ev in events:
        if ev.get("type") != "user":
            continue
        blocks = [b for b in ev["message"].get("content") or [] if isinstance(b, dict) and b.get("type") == "tool_result"]
        if len(blocks) != 1:
            continue
        short = names.get(blocks[0]["tool_use_id"], "").rsplit("__", 1)[-1]
        if short == "get_for_you_feed":
            # The model also quotes the feed's ids in its text: swap them everywhere in the file.
            old = [p["universal_paper_id"] for p in json.loads(ev["tool_use_result"][0]["text"])["papers"]]
            replace.update({o: n for o, n in zip(old, FOR_YOU, strict=True) if o != n})
            _set_result(ev, compact({"papers": [{"universal_paper_id": i} for i in FOR_YOU]}), persisted=False, ids=ids)
        elif payloads and short in payloads:
            text, persisted = payloads[short]
            _set_result(ev, text, persisted=persisted, ids=ids)
        elif isinstance(blocks[0].get("content"), str) and blocks[0]["content"].startswith("<persisted-output>"):
            _set_result(ev, ev["tool_use_result"][0]["text"], persisted=True, ids=ids)
    out = "".join(json.dumps(ev) + "\n" for ev in events)
    for old, new in replace.items():
        out = re.sub(rf"\b{re.escape(old)}\b", new, out)
    path.write_text(out, encoding="utf-8", newline="\n")


def check(data: dict[str, Any]) -> None:
    """The properties the tests rely on (fails loudly if an edit above breaks one)."""
    folders = data["folders"]
    where: dict[str, set[str]] = {}
    for f in folders:
        for p in f["papers"]:
            where.setdefault(p["universal_paper_id"], set()).add(f["name"])
    assert len(folders) == N_FOLDERS and len(where) == N_PAPERS
    assert {f["type"] for f in folders} >= {"default-to-read", "default-reading", "default-completed",
                                            "default-publications", "private-papers", "custom"}
    assert where[WTR_AND_RL] == {"Want to read", RL_NAME} and where[CUSTOM_ONLY] == {"Foundation Models"}
    assert where[WTR_ONLY] == where[WTR_ONLY_B] == where[WTR_VANISHES] == {"Want to read"}
    assert where[HOSTED] == {"Want to read", "Reading Group"} and where[PRIVATE] == {"Private Papers"}
    assert where[MEMBERSHIP_PAPER] == {"Foundation Models"} and where[DATASETS_ONLY] == {DATASETS_NAME}
    datasets = next(f for f in folders if f["name"] == DATASETS_NAME)["papers"]
    assert len(datasets) == N_DATASETS and all(where[p["universal_paper_id"]] == {DATASETS_NAME} for p in datasets)
    wtr = [p["universal_paper_id"] for p in next(f for f in folders if f["folder_id"] == WTR)["papers"]]
    assert WTR_VANISHES not in wtr[:5] and WTR_ONLY in wtr[:5]
    assert not set(FOR_YOU) & set(where)


def write_fixtures() -> None:
    check(library())
    (FIXTURES / "list_library.json").write_text(compact(library()), encoding="utf-8", newline="\n")
    (FIXTURES / "list_library_membership.json").write_text(compact(membership()), encoding="utf-8", newline="\n")
    (FIXTURES / "get_for_you_feed.json").write_text(
        compact({"papers": [{"universal_paper_id": i} for i in FOR_YOU]}), encoding="utf-8", newline="\n")
    _rewrite_stream("stream_list_library.jsonl", 1, {"list_library": (compact(library()), False)})
    _rewrite_stream("stream_persisted_list_library.jsonl", 2, {"list_library": (compact(large_library()), True)})
    _rewrite_stream("stream_persisted_paper_content.jsonl", 3)
    _rewrite_stream("stream_multi_tools.jsonl", 4)


if __name__ == "__main__":
    write_fixtures()
    sys.exit(0)
