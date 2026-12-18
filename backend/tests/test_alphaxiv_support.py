"""Shared fakes for the alphaxiv/sync tests (no tests here).

`Bridge` plugs into the `fake_claude` fixture and answers relay prompts written by
alphaxiv.call_tools: it reads the requested calls from the prompt's JSON lines and returns a ClaudeRun
whose tool calls carry canned results, exactly like a well-behaved bridge model would.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from research_assist.claude_cli import ALPHAXIV_PREFIX, ClaudeRun, ToolCall

FIXTURES = Path(__file__).parent / "fixtures"
_CALL_LINE = re.compile(r'^\{"tool": .*\}$', re.M)

Responder = Callable[[dict[str, Any]], "str | tuple[str, bool]"]


def requested_calls(prompt: str) -> list[tuple[str, dict[str, Any]]]:
    """The (full tool name, args) pairs a relay prompt asks for."""
    out = []
    for line in _CALL_LINE.findall(prompt):
        d = json.loads(line)
        out.append((d["tool"], d["arguments"]))
    return out


def library_fixture() -> dict[str, Any]:
    return json.loads((FIXTURES / "list_library.json").read_text(encoding="utf-8"))


class Bridge:
    """fake_claude handler: answers each requested call with responders[short_name](args)."""

    def __init__(self, fake_claude: Any, **responders: Responder | str):
        self.responders: dict[str, Responder] = {}
        for name, r in responders.items():
            self.on(name, r)
        self.sessions: list[list[tuple[str, dict[str, Any]]]] = []
        self.skip: set[str] = set()          # short names the "model" forgets to call (first time only)
        self.library: dict[str, Any] = library_fixture()
        fake_claude.handler = self

    def on(self, short_name: str, responder: Responder | str) -> None:
        self.responders[short_name] = responder if callable(responder) else (lambda _a, _r=responder: _r)

    def __call__(self, prompt: str, **kwargs: Any) -> ClaudeRun:
        calls = requested_calls(prompt)
        assert calls, f"not a relay prompt: {prompt[:200]!r}"
        self.sessions.append(calls)
        tcs = []
        for i, (name, args) in enumerate(calls):
            short = name.removeprefix(ALPHAXIV_PREFIX)
            if short in self.skip:
                self.skip.discard(short)
                continue
            if short == "list_library" and short not in self.responders:
                out: Any = json.dumps(self.library)
            else:
                out = self.responders[short](args)
            is_error = False
            if isinstance(out, tuple):
                out, is_error = out
            tcs.append(ToolCall(id=f"t{len(self.sessions)}_{i}", name=name, input=copy.deepcopy(args),
                                result_text=out, is_error=is_error))
        return ClaudeRun(ok=True, result_text="DONE", tool_calls=tcs, mcp_status={"claude.ai Alphaxiv": "connected"})

    def calls_of(self, *short_names: str) -> list[tuple[str, dict[str, Any]]]:
        """All requested calls (short name, args) across sessions, filtered by tool."""
        out = []
        for s in self.sessions:
            for name, args in s:
                short = name.removeprefix(ALPHAXIV_PREFIX)
                if not short_names or short in short_names:
                    out.append((short, args))
        return out

    # helpers to edit the fake remote library ------------------------------------------------
    def folder(self, type_or_name: str) -> dict[str, Any]:
        for f in self.library["folders"]:
            if f["type"] == type_or_name or f["name"] == type_or_name:
                return f
        raise KeyError(type_or_name)

    def put(self, folder: str, paper_id: str, title: str = "A paper", ptype: str = "public") -> None:
        f = self.folder(folder)
        f["papers"] = [p for p in f["papers"] if p["universal_paper_id"] != paper_id]
        f["papers"].append({"universal_paper_id": paper_id, "title": title, "type": ptype,
                            "publication_date": "2026-01-02"})
        f["paper_count"] = len(f["papers"])

    def take(self, folder: str, paper_id: str) -> None:
        f = self.folder(folder)
        f["papers"] = [p for p in f["papers"] if p["universal_paper_id"] != paper_id]
        f["paper_count"] = len(f["papers"])

    def folders_of(self, paper_id: str) -> set[str]:
        return {f["type"] if f["type"] != "custom" else f["name"] for f in self.library["folders"]
                if any(p["universal_paper_id"] == paper_id for p in f.get("papers") or [])}
