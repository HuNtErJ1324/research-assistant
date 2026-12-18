"""The agent harness adapter: run the harness headlessly and parse its stream.

The harness Research Assist runs today is Claude Code's CLI (`claude`, or RA_CLAUDE_BIN) on this host.
Why the CLI: the user's claude.ai login carries the alphaXiv connector (mcp__claude_ai_Alphaxiv__*),
so a `claude -p` process on this server can call alphaXiv tools without a separate OAuth flow.

Verified behaviour of `claude -p` (v2.1.x) that this module relies on:
  * The prompt is read from stdin (avoids argv length limits for big contexts).
  * `--output-format stream-json --verbose` emits one JSON event per line:
      {"type":"system","subtype":"init","tools":[...],"mcp_servers":[{"name","status"}],...}
      {"type":"assistant","message":{"content":[{"type":"tool_use","id","name","input"}|{"type":"text",...}]}}
      {"type":"user","message":{"content":[{"type":"tool_result","tool_use_id","content":[{"type":"text","text"}],"is_error"?}]},
       "tool_use_result": <raw tool output>}
      {"type":"result","subtype":"success"|"error_*","is_error":bool,"result":str,"structured_output":<json|null>,
       "total_cost_usd":float,"duration_ms":int,"num_turns":int,"session_id":str}
    Tool results therefore arrive verbatim: callers read data from ToolCall.result_text, never from
    model-written text.
  * Large tool results (seen from ~70 KB, e.g. get_paper_content's full-text fallback) are saved to
    <config>/projects/<slug>/<session>/tool-results/*.json (<config> is $CLAUDE_CONFIG_DIR, else ~/.claude)
    and the tool_result content (what the model sees) becomes a ~2 KB preview: "<persisted-output>\\nOutput
    too large (151.4KB). Full output saved to: …\\nPreview (first 2KB):\\n…\\n</persisted-output>". The
    event's top-level "tool_use_result" still carries the raw output (a string, a list of
    {"type":"text","text"} blocks, or a dict with "content"), so parse_stream takes result_text from there.
    This persistence stays on: it keeps the relay model's context small while the app reads the raw data.
  * `--json-schema '<schema>'` makes the model finish by calling StructuredOutput; the validated object
    is in the result event's "structured_output".
  * MCP tools are deferred: the model first calls ToolSearch (allowed automatically) to load them.
  * DO NOT pass --no-session-persistence, --tools, --bare or --setting-sources: each of them stops the
    claude.ai connectors (alphaXiv) from loading. Built-in tools are blocked with --disallowedTools.
  * MAX_MCP_OUTPUT_TOKENS is raised so large tool results (library listings, reports) are not truncated.

At most _MAX_CONCURRENT claude processes run at once. run_claude waits for a free slot for at most
`slot_wait_s` (the wait counts against `timeout_s`) and raises ClaudeBusy when none frees up, so request
handlers can answer "busy" quickly instead of hanging behind a long background run.

Tests replace `run_claude` (monkeypatch research_assist.claude_cli.run_claude) or feed recorded
streams to `parse_stream`; see tests/fixtures/stream_*.jsonl.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .config import get_config

ALPHAXIV_PREFIX = "mcp__claude_ai_Alphaxiv__"

# Built-in tools a headless run never needs. ToolSearch and StructuredOutput stay available.
DISALLOWED_BUILTINS = [
    "Bash", "Edit", "Write", "NotebookEdit", "Read", "Glob", "Grep", "WebFetch", "WebSearch",
    "Task", "Agent", "Skill", "TodoWrite", "KillShell", "BashOutput", "SlashCommand",
]

# At most this many claude processes at once (each is a ~300MB node process).
_MAX_CONCURRENT = 2
_slots = threading.BoundedSemaphore(_MAX_CONCURRENT)
# Callers that don't pass slot_wait_s wait for a free slot for up to this share of their timeout, so a
# run that had to wait still keeps at least the rest of its budget. Request handlers pass a short wait.
DEFAULT_SLOT_WAIT_SHARE = 0.5

# Start of the preview the CLI puts in place of a large tool result (see the module docstring).
PERSISTED_OUTPUT_TAG = "<persisted-output>"


class ClaudeError(RuntimeError):
    """The claude process could not be run or produced no usable result."""


class ClaudeBusy(ClaudeError):
    """No claude slot freed up within the wait (other runs are in progress); retry later."""


def is_persisted_preview(text: str | None) -> bool:
    """Whether a tool result is the CLI's "<persisted-output>" preview rather than the tool's output."""
    return bool(text) and text.lstrip().startswith(PERSISTED_OUTPUT_TAG)


@dataclass
class ToolCall:
    id: str
    name: str                     # full tool name, e.g. "mcp__claude_ai_Alphaxiv__list_library"
    input: dict[str, Any]
    # The tool's output: concatenated text blocks of the tool result, or the event's raw tool_use_result
    # when the CLI replaced a large result with a preview (None if no result).
    result_text: str | None = None
    is_error: bool = False

    @property
    def short_name(self) -> str:
        return self.name.removeprefix(ALPHAXIV_PREFIX)


@dataclass
class ClaudeRun:
    ok: bool                      # result event present, subtype == "success", not is_error
    result_text: str = ""         # final assistant text ("result" field)
    structured: Any | None = None # structured_output (when json_schema was given)
    tool_calls: list[ToolCall] = field(default_factory=list)
    cost_usd: float | None = None
    duration_ms: int | None = None
    num_turns: int | None = None
    session_id: str | None = None
    subtype: str | None = None    # result subtype ("success", "error_max_turns", ...)
    error: str | None = None      # human-readable error when not ok
    mcp_status: dict[str, str] = field(default_factory=dict)  # server name -> status at init

    def calls_named(self, short_name: str) -> list[ToolCall]:
        """Tool calls for an alphaXiv tool by its short name (e.g. "discover_papers")."""
        return [t for t in self.tool_calls if t.short_name == short_name or t.name == short_name]


def alphaxiv_tool(short_name: str) -> str:
    return ALPHAXIV_PREFIX + short_name


def _tool_result_text(block: dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def _raw_tool_output(value: Any) -> str | None:
    """Text of a user event's top-level tool_use_result: a string, a list of {"type":"text","text"}
    blocks, or a dict holding either under "content". None when it has no text."""
    if isinstance(value, dict):
        value = value.get("content")
    if isinstance(value, str):
        return value or None
    if isinstance(value, list):
        parts = [p.get("text", "") for p in value if isinstance(p, dict) and p.get("type") == "text"]
        return "".join(parts) or None
    return None


def parse_stream(lines: Iterable[str | dict[str, Any]]) -> ClaudeRun:
    """Turn stream-json lines (or already-decoded events) into a ClaudeRun."""
    run = ClaudeRun(ok=False)
    calls: dict[str, ToolCall] = {}
    order: list[str] = []
    saw_result = False
    for raw in lines:
        if isinstance(raw, dict):
            ev = raw
        else:
            raw = raw.strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
        t = ev.get("type")
        if t == "system" and ev.get("subtype") == "init":
            run.session_id = ev.get("session_id")
            for s in ev.get("mcp_servers") or []:
                if isinstance(s, dict) and s.get("name"):
                    run.mcp_status[s["name"]] = s.get("status", "")
        elif t == "assistant":
            for b in (ev.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tc = ToolCall(id=b.get("id", ""), name=b.get("name", ""), input=b.get("input") or {})
                    if tc.id not in calls:
                        order.append(tc.id)
                    calls[tc.id] = tc
        elif t == "user":
            results = [b for b in (ev.get("message") or {}).get("content") or []
                       if isinstance(b, dict) and b.get("type") == "tool_result"]
            for b in results:
                tc = calls.get(b.get("tool_use_id", ""))
                if tc is None:
                    continue
                text = _tool_result_text(b)
                if is_persisted_preview(text) and len(results) == 1:
                    # A large result: the model saw only a preview; the raw output is in the event's
                    # top-level tool_use_result (toolUseResult in saved transcripts). It belongs to this
                    # result only when the event carries one result, which is how the CLI emits them.
                    raw = _raw_tool_output(ev.get("tool_use_result", ev.get("toolUseResult")))
                    if raw is not None:
                        text = raw
                tc.result_text = text
                tc.is_error = bool(b.get("is_error"))
        elif t == "result":
            saw_result = True
            run.subtype = ev.get("subtype")
            run.result_text = ev.get("result") or ""
            run.structured = ev.get("structured_output")
            run.cost_usd = ev.get("total_cost_usd")
            run.duration_ms = ev.get("duration_ms")
            run.num_turns = ev.get("num_turns")
            run.session_id = ev.get("session_id") or run.session_id
            run.ok = run.subtype == "success" and not ev.get("is_error")
            if not run.ok:
                # "success" with is_error set: claude ran but answered with an error (e.g. "Not logged in")
                run.error = (f"the harness reported an error: {run.result_text[:500]}" if run.subtype == "success"
                             else f"the agent run ended with {run.subtype}: {run.result_text[:500]}")
    run.tool_calls = [calls[i] for i in order]
    if not saw_result:
        run.error = run.error or "the agent run produced no result event"
    return run


def _busy_message(waited: float) -> str:
    return (
        f"the agent is busy: {_MAX_CONCURRENT} runs are already in progress (e.g. the daily brief or a question "
        f"about a paper) and none finished within {waited:.0f}s; try again in a minute"
    )


def _take_slot(timeout_s: float, slot_wait_s: float | None) -> float:
    """Take a claude slot, waiting at most slot_wait_s (capped at timeout_s); returns the seconds waited.

    Raises ClaudeBusy if no slot frees up in time. The caller must release the slot.
    """
    wait = timeout_s * DEFAULT_SLOT_WAIT_SHARE if slot_wait_s is None else slot_wait_s
    wait = max(0.0, min(wait, timeout_s))
    started = time.monotonic()
    if not _slots.acquire(timeout=wait):
        raise ClaudeBusy(_busy_message(time.monotonic() - started))
    return time.monotonic() - started


def run_claude(
    prompt: str,
    *,
    model: str = "haiku",
    allowed_tools: list[str] | tuple[str, ...] = (),
    json_schema: dict[str, Any] | None = None,
    append_system_prompt: str | None = None,
    max_turns: int = 10,
    timeout_s: float = 600,
    effort: str | None = None,
    max_budget_usd: float | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    slot_wait_s: float | None = None,
) -> ClaudeRun:
    """Run `claude -p` once and return the parsed run.

    Raises ClaudeError only when the process can't start or times out; a run that started but ended
    badly comes back with ok=False and .error set (tool results gathered so far are still included).
    `allowed_tools` are full tool names (use alphaxiv_tool("discover_papers")).

    `timeout_s` bounds the whole call, including the wait for a free slot (at most _MAX_CONCURRENT
    claude processes run at once). `slot_wait_s` caps that wait (default: DEFAULT_SLOT_WAIT_SHARE of
    timeout_s); when no slot frees up in time ClaudeBusy is raised and nothing is started. Request
    handlers pass a few seconds; background jobs keep the default or pass more (and a timeout_s that
    leaves room for the run after the wait).
    """
    if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("RA_ALLOW_CLAUDE_IN_TESTS") != "1":
        # Belt and braces with conftest: a real run would act on the developer's own alphaXiv account.
        raise ClaudeError("real claude CLI is disabled under pytest (use the fake_claude fixture)")
    cfg = get_config()
    claude = cfg.claude_bin
    if not (os.path.isabs(claude) and os.access(claude, os.X_OK)) and shutil.which(claude) is None:
        raise ClaudeError(f"the harness isn't installed ({claude!r} not found); set RA_CLAUDE_BIN")

    argv = [
        claude, "-p",
        "--model", model,
        "--output-format", "stream-json", "--verbose",
        "--max-turns", str(max_turns),
        "--disallowedTools", " ".join(DISALLOWED_BUILTINS),
    ]
    if allowed_tools:
        argv += ["--allowedTools", " ".join(allowed_tools)]
    if json_schema is not None:
        argv += ["--json-schema", json.dumps(json_schema)]
    if append_system_prompt:
        argv += ["--append-system-prompt", append_system_prompt]
    if effort:
        argv += ["--effort", effort]
    if max_budget_usd is not None:
        argv += ["--max-budget-usd", f"{max_budget_usd:.2f}"]

    env = dict(os.environ)
    env.setdefault("MAX_MCP_OUTPUT_TOKENS", "200000")
    env["DISABLE_AUTOUPDATER"] = "1"
    workdir: Path = cfg.claude_workdir
    workdir.mkdir(parents=True, exist_ok=True)

    events: list[dict[str, Any]] = []
    stderr_tail: list[str] = []
    waited = _take_slot(timeout_s, slot_wait_s)
    try:
        run_budget = timeout_s - waited
        if run_budget <= 0:
            raise ClaudeBusy(_busy_message(waited))
        try:
            proc = subprocess.Popen(
                argv, cwd=workdir, env=env, text=True, encoding="utf-8", errors="replace",
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        except OSError as e:
            raise ClaudeError(f"could not start the harness: {e}") from e

        def _drain_stderr() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                stderr_tail.append(line.rstrip())
                del stderr_tail[:-20]

        threading.Thread(target=_drain_stderr, daemon=True).start()
        timed_out_flag = threading.Event()

        def _kill() -> None:
            timed_out_flag.set()
            _kill_tree(proc)

        killer = threading.Timer(run_budget, _kill)
        killer.start()
        try:
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except BrokenPipeError:
                pass
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                events.append(ev)
                if on_event is not None:
                    try:
                        on_event(ev)
                    except Exception:
                        pass
            proc.wait()
        finally:
            killer.cancel()
        timed_out = timed_out_flag.is_set()
    finally:
        _slots.release()

    run = parse_stream(events)
    if timed_out:
        raise ClaudeError(
            f"the agent run timed out after {timeout_s:.0f}s"
            + (f" ({waited:.0f}s of it waiting for a free slot)" if waited >= 1 else "")
        )
    if not events:
        raise ClaudeError(f"the harness exited {proc.returncode} with no output: {' | '.join(stderr_tail)[-800:]}")
    if not run.ok and stderr_tail and run.error:
        run.error += f" (stderr: {' | '.join(stderr_tail)[-400:]})"
    return run


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    """Kill the claude process. On Windows `claude` may be a .cmd shim (npm install) whose node child
    would outlive cmd.exe and keep the output pipe open, so kill the whole process tree there."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=10,
                           check=False)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def alphaxiv_connected(run: ClaudeRun) -> bool | None:
    """Whether the alphaXiv connector was available in a run (None if unknown)."""
    for name, status in run.mcp_status.items():
        if "alphaxiv" in name.lower():
            return status in ("connected", "pending")
    return None


def claude_available() -> bool:
    claude = get_config().claude_bin
    return bool((os.path.isabs(claude) and os.access(claude, os.X_OK)) or shutil.which(claude))


# ------------------------------------------------------------------------------------------------
# Connection state: is there a signed-in harness whose alphaXiv connector works? (Settings → Connections →
# Agent harness, and the scheduler, which leaves alphaXiv and AI work alone until it is, instead of piling
# up failures)
# ------------------------------------------------------------------------------------------------
ConnectionState = Literal["missing", "signed_out", "no_connector", "ready"]
AUTH_STATUS_TTL_S = 600.0       # trust a "signed in" answer this long ...
AUTH_STATUS_RETRY_S = 120.0     # ... and ask again this soon after "signed out" / no answer
AUTH_STATUS_TIMEOUT_S = 20.0
ALPHAXIV_PROBLEM_KEY = "claude:alphaxiv_problem"
_auth_lock = threading.Lock()
_auth_cache: dict[str, tuple[float, bool | None]] = {}   # claude_bin -> (expires_at monotonic, answer)


def _probe_auth_status(claude: str) -> bool | None:
    """`claude auth status` (prints JSON with "loggedIn" and exits 1 when signed out; no model call).
    None when the CLI can't say (an older version without the command, a timeout, unexpected output)."""
    if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("RA_ALLOW_CLAUDE_IN_TESTS") != "1":
        return None   # tests patch this function; never ask the developer's own claude
    try:
        proc = subprocess.run(
            [claude, "auth", "status"], capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=AUTH_STATUS_TIMEOUT_S, check=False, cwd=get_config().claude_workdir,
            env={**os.environ, "DISABLE_AUTOUPDATER": "1"},
        )
        data = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    logged_in = data.get("loggedIn") if isinstance(data, dict) else None
    return logged_in if isinstance(logged_in, bool) else None


def auth_status(*, refresh: bool = False) -> bool | None:
    """Whether the claude CLI is signed in (cached); None when unknown or claude is missing."""
    if not claude_available():
        return None
    claude = get_config().claude_bin
    now = time.monotonic()
    with _auth_lock:
        cached = _auth_cache.get(claude)
        if cached is not None and not refresh and now < cached[0]:
            return cached[1]
    answer = _probe_auth_status(claude)
    with _auth_lock:
        _auth_cache[claude] = (now + (AUTH_STATUS_TTL_S if answer else AUTH_STATUS_RETRY_S), answer)
    return answer


def reset_auth_cache() -> None:
    with _auth_lock:
        _auth_cache.clear()


def note_alphaxiv_problem(error: str) -> None:
    """Remember that a claude run couldn't use the alphaXiv connector (cleared by the next run that can)."""
    from . import db

    db.set_kv(ALPHAXIV_PROBLEM_KEY, {"error": " ".join(error.split())[:600], "at": db.now_iso()})


def clear_alphaxiv_problem() -> None:
    from . import db

    if db.get_kv(ALPHAXIV_PROBLEM_KEY):
        db.set_kv(ALPHAXIV_PROBLEM_KEY, None)


def alphaxiv_problem() -> dict[str, str] | None:
    """{error, at} of the last run that found no working alphaXiv connector, or None."""
    from . import db

    v = db.get_kv(ALPHAXIV_PROBLEM_KEY)
    return v if isinstance(v, dict) and v.get("at") else None


def connection_state(*, refresh: bool = False) -> tuple[ConnectionState, str | None]:
    """(state, detail): no claude CLI, signed out, signed in but the last alphaXiv run failed (detail = its
    error), or ready (signed in, or a CLI too old to say, with no recorded connector problem)."""
    if not claude_available():
        return "missing", (f"the harness isn't installed ({get_config().claude_bin!r} not found); install Claude Code "
                           "or set RA_CLAUDE_BIN")
    if auth_status(refresh=refresh) is False:
        return "signed_out", "the harness isn't signed in"
    problem = alphaxiv_problem()
    if problem is not None:
        return "no_connector", problem["error"]
    return "ready", None


def can_run() -> bool:
    """A claude run can start and authenticate (the alphaXiv connector may still be missing)."""
    return connection_state()[0] not in ("missing", "signed_out")


SIGN_IN_STEPS = (
    "run `claude` once as the user that runs Research Assist (in Docker: `docker compose exec -it research-assist "
    "claude`), type /login, then Settings → Connections → Agent harness → Check again"
)


def unavailable_reason(what: str) -> str | None:
    """Why `what` (e.g. "Suggesting interests") can't start now, and what to do about it, when the harness
    isn't installed or isn't signed in; None when an agent run can start. Checked before starting a job that
    can only run through the harness, so it is refused at once instead of failing in Settings → Jobs."""
    state, detail = connection_state()
    if state == "missing":
        return f"{what} runs through the agent harness: {detail}"
    if state == "signed_out":
        return f"{what} runs through the agent harness, which isn't signed in on this server: {SIGN_IN_STEPS}"
    return None


def claude_config_dir() -> Path:
    """Where Claude Code keeps its settings and transcripts: $CLAUDE_CONFIG_DIR, else ~/.claude."""
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".claude"


def prune_sessions(max_age_days: float = 3.0) -> int:
    """Delete saved session transcripts of our headless runs (they accumulate under <config>/projects)."""
    workdir = str(get_config().claude_workdir.resolve())
    slug = re.sub(r"[^A-Za-z0-9]", "-", workdir)
    d = claude_config_dir() / "projects" / slug
    if not d.is_dir():
        return 0
    cutoff = time.time() - max_age_days * 86400
    removed = 0
    for f in d.glob("*.jsonl"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
                removed += 1
        except OSError:
            pass
    return removed
