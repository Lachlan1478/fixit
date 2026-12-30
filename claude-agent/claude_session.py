"""
claude_session.py — Claude Code CLI streaming session.

Spawns `claude --print --output-format stream-json --verbose --dangerously-skip-permissions`
and yields simplified events for the phone UI. Uses --resume <session_id> to maintain
multi-turn conversation history per agent_id natively via Claude Code.

Logging
-------
Two structured JSONL logs are written to logs/:

  events.jsonl  — one entry per raw event from Claude (detailed trace)
  sessions.jsonl — one entry per completed task (summary: timing, tokens, cost, tools)
"""

import asyncio
import json
import logging
import os
import re
import sys
import time
import urllib.parse
from collections.abc import AsyncIterator
from datetime import datetime, timezone

import analytics
import rate_limit as rl

logger = logging.getLogger(__name__)

# Browsable/containment root (kept in sync with server.py); override with AGENT_WORKSPACE.
WORKSPACE_ROOT = os.path.abspath(os.environ.get("AGENT_WORKSPACE") or os.path.join(os.path.dirname(__file__), ".."))
# Where the claude CLI actually runs (its cwd + advertised project root).
# Defaults to the browsable root; override with AGENT_HOME to anchor Claude in a
# subdirectory while still allowing the Explorer to browse the wider workspace.
SESSION_CWD = os.path.abspath(os.environ.get("AGENT_HOME") or WORKSPACE_ROOT)
# Where prompts/responses are logged; AGENT_LOGS_DIR overrides (tests point it at a temp dir).
LOGS_DIR = os.environ.get("AGENT_LOGS_DIR") or os.path.join(os.path.dirname(__file__), "logs")

# Seconds of stdout silence before the subprocess is considered hung
_DEFAULT_IDLE_TIMEOUT_S = 600.0

# Bytes read per stderr drain iteration
_STDERR_CHUNK_SIZE = 64 * 1024

# Maps agent_id → Claude Code session_id for --resume
_agent_sessions: dict[str, str] = {}

# Maps agent_id → the cwd its current session was created in. The CLI stores
# sessions per project directory, so a session can only be resumed from the
# same cwd; a different cwd starts a fresh conversation.
_agent_session_cwd: dict[str, str] = {}

# Conversation history per agent_id
_conversation_history: dict[str, list[dict]] = {}

# Per-agent locks: serialise concurrent tasks that target the same agent_id
_agent_locks: dict[str, asyncio.Lock] = {}

# Detached task pumps, referenced so the event loop never garbage-collects them
_background_tasks: set[asyncio.Task] = set()

# agent_id → the claude CLI process of its running task, so a user can stop it
_procs: dict[str, asyncio.subprocess.Process] = {}
_stop_requested: set[str] = set()

# Last rate-limit snapshot the CLI reported (5h / 7d windows), shown in status bars
_last_limits: dict | None = None


class LiveRun:
    """Events of an agent's current (or most recent) run, so a client can re-attach mid-stream."""

    def __init__(self, prompt: str = "") -> None:
        self.prompt = prompt
        self.events: list[dict] = []
        self.done = False
        self.finished_at: float | None = None
        self.changed = asyncio.Event()

    def _notify(self) -> None:
        # Swap in a fresh Event so every follower wakes and none has to clear() it for the others.
        self.changed.set()
        self.changed = asyncio.Event()

    def add(self, event: dict) -> None:
        self.events.append(event)
        self._notify()

    def finish(self) -> None:
        self.done = True
        self.finished_at = time.time()
        self._notify()

    def snapshot(self) -> tuple[list[dict], bool]:
        return list(self.events), self.done


LIVE_RUN_TTL_S = 600.0
_live_runs: dict[str, LiveRun] = {}


def get_live_run(agent_id: str) -> LiveRun | None:
    """The agent's in-flight run, or one finished within LIVE_RUN_TTL_S; else None."""
    run = _live_runs.get(agent_id)
    if run is None:
        return None
    if run.done and run.finished_at and time.time() - run.finished_at > LIVE_RUN_TTL_S:
        _live_runs.pop(agent_id, None)
        return None
    return run

# Context window assumed per model when the CLI does not say (matches the status line default)
CONTEXT_WINDOW = 200_000

# Tool output forwarded to the UI per call (the full text is still in events.jsonl)
TOOL_RESULT_CHARS = 8_000

# events.jsonl is renamed with a timestamp once it passes this; sessions.jsonl never rotates (it backs the picker)
EVENTS_ROTATE_BYTES = 50 * 1024 * 1024

# Image extensions that trigger an inline image event in the UI
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"}

# System prompt injected into every Claude session so it can exploit the UI features
_SYSTEM_PROMPT_TEMPLATE = """\
You are running inside **Claude Agent** — a mobile-first developer interface. \
Images you produce appear inline in the user's feed as tappable thumbnails.

## Screenshot reflex — do this automatically, no explanation needed

Whenever the user says anything like "show me", "screenshot", "what does X look like", \
"preview", "visualise", "capture", or asks about the appearance of a URL or app — \
immediately run:

    python claude-agent/screenshot.py <url> <short_name>

That's it. Don't explain what you're doing, don't ask for confirmation, just run the \
command. The image will appear in the feed automatically.

Examples:
- "show me google.com"  →  python claude-agent/screenshot.py https://google.com google
- "screenshot the app"  →  python claude-agent/screenshot.py http://localhost:3000 app
- "what does the habit tracker look like"  →  python claude-agent/screenshot.py http://localhost:8007/static/habits.html habits

If playwright isn't installed, install it first:
    pip install playwright && python -m playwright install chromium

Any other Playwright script you write MUST launch Chromium with the agent's quiet options — \
`sys.path.insert(0, "claude-agent"); from browser import launch_options; p.chromium.launch(**launch_options())` — \
never a bare `p.chromium.launch()`: on macOS a bare launch probes the user's other browsers and pops a \
"python3.12 would like to access data from other apps" dialog on their screen every time.

## Other UI capabilities

- **HTML preview** — files written to claude-agent/static/ auto-load in a live iframe.
- **Any image file** you write (.png .jpg .gif .svg .webp) appears inline in the feed.
- **TodoWrite** renders as a live checklist — use it to show your plan before multi-step tasks.
- **Bash output** is expandable — users tap to see full stdout/stderr.

## Workspace

- Your current working directory IS the project root: __CWD__
- Write files using paths relative to that directory (e.g. claude-agent/static/result.html), \
or absolute paths that start with the exact root above.
- Never write to a similarly-named sibling directory. Files written outside this root do NOT \
appear in the user's file browser or live preview, so the work looks lost.
"""


_DASHBOARD_PROMPT_TEMPLATE = """\
You are running inside the **Projects tab** of the user's LifeTracker dashboard \
(`/workspace`) — a VS Code-style workbench in the browser: an Explorer, file tabs and \
several Claude terminals side by side. The user does all their coding here, so "the \
dashboard", "the Projects tab", "the workbench" and "this terminal" mean this surface, \
and you are the Claude in one of its terminals.

## How it is wired

- Workbench UI: __WORKSPACE__/lifetracker/apps/web/src/components/workspace \
(spec: __WORKSPACE__/lifetracker/specs/013-workbench.md).
- It reaches you through the dashboard's `/agent/*` proxy to the agent server in \
__AGENT_DIR__ (port 8007, LaunchAgent `com.claude.phone`), which spawned you with \
`claude --print`.
- You are headless: nobody can answer a permission dialog or a question mid-run. \
Decide, state the assumption, and the user corrects you in their next message.

## What the terminal shows

- Your text renders as markdown: headings, nested lists, bold, italic, inline and \
fenced code, links. Tables do not render — use lists.
- Tool calls print as in Claude Code, each with an expandable result; thinking is dimmed.
- A TodoWrite list renders as a live checklist.
- An image you create with the Write tool (in practice an .svg) appears inline. Any \
other image does not: give its path and the user opens it from the Explorer.
- Files you change with Edit or Write refresh in the Explorer.

## Screenshots

When the user says "show me", "screenshot", "what does X look like", or asks how a page \
looks, run this without asking:

    __PYTHON__ __AGENT_DIR__/screenshot.py <url> <short_name>

The PNG lands in __AGENT_DIR__/static/screenshots/<short_name>.png. Read it to check the \
result, then tell the user the path. The dashboard itself is http://localhost:3000.

Any other Playwright script you write MUST launch Chromium with the agent's quiet options — \
`sys.path.insert(0, "__AGENT_DIR__"); from browser import launch_options; p.chromium.launch(**launch_options())` — \
never a bare `p.chromium.launch()`: on macOS a bare launch probes the user's other browsers and pops a \
"python3.12 would like to access data from other apps" dialog on their screen every time.

## Other sessions

- Other terminals in this tab may be running Claude in the same working tree right now. \
Run `git status` before staging and stage only the files you changed.
- Redeploying the dashboard's web app drops the user's stream, not your run; the terminal \
re-attaches when the app is back.
- Restarting the agent server ends every running session, yours included. Make it the \
last step of a turn and say so first.

## Workspace

- Your working directory is __CWD__, the folder chosen in this terminal's header.
- The Explorer shows __WORKSPACE__; files written outside it do not appear there.
"""


def _system_prompt(cwd: str, source: str = "phone") -> str:
    if source != "dashboard":
        return _SYSTEM_PROMPT_TEMPLATE.replace("__CWD__", cwd)
    return (
        _DASHBOARD_PROMPT_TEMPLATE.replace("__CWD__", cwd)
        .replace("__WORKSPACE__", WORKSPACE_ROOT)
        .replace("__AGENT_DIR__", os.path.dirname(os.path.abspath(__file__)))
        .replace("__PYTHON__", sys.executable)
    )


_SYSTEM_PROMPT = _system_prompt(SESSION_CWD)

# Short name → full model ID
_MODELS: dict[str, str] = {
    "haiku":  "claude-haiku-4-5-20251001",
    "sonnet": "claude-sonnet-4-6",
    "opus":   "claude-opus-5-5",
    "fable":  "claude-fable-5-2",
}

# UI permission modes → the CLI's --permission-mode value.
#   auto        — full autonomy, nothing is asked (the historical behaviour)
#   acceptEdits — file edits auto-apply; Bash runs only if allowed by settings
#   plan        — read-only; Claude returns a plan and makes no changes
_PERMISSION_MODES: dict[str, str] = {
    "auto":        "bypassPermissions",
    "acceptEdits": "acceptEdits",
    "plan":        "plan",
}
_DEFAULT_MODE = "auto"
# Headless (--print) can't prompt, so in acceptEdits any command not matched by
# a permissions.allow rule (user settings, or a trusted cwd's .claude/settings*)
# is denied rather than asked.


def get_history(agent_id: str) -> list[dict]:
    return _conversation_history.get(agent_id, [])


# agent_id → start time of its running task; names the file the run's events are saved to
_run_started: dict[str, str] = {}
HISTORY_EVENTS_BYTES = 3_000_000


def _transcript_path(ts: str) -> str:
    return os.path.join(LOGS_DIR, "transcripts", re.sub(r"[^A-Za-z0-9-]", "_", ts) + ".json")


def _save_transcript(ts: str, events: list[dict]) -> None:
    """Keep the events a run streamed, under the timestamp its history turn carries."""
    path = _transcript_path(ts)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(events, fh)
    except OSError as e:
        logger.error("Failed to save transcript %s: %s", path, e)


def history_with_events(agent_id: str) -> list[dict]:
    """History whose prompts also carry the events their run streamed, newest first until HISTORY_EVENTS_BYTES is spent."""
    turns = [dict(t) for t in get_history(agent_id)]
    spent = 0
    for t in reversed(turns):
        if t.get("role") != "user" or not t.get("ts"):
            continue
        try:
            with open(_transcript_path(t["ts"]), encoding="utf-8") as fh:
                raw = fh.read()
            events = json.loads(raw)
        except (OSError, ValueError):
            continue
        if spent and spent + len(raw) > HISTORY_EVENTS_BYTES:
            break
        spent += len(raw)
        t["events"] = events
    return turns


def context_usage(usage: dict) -> dict:
    """Tokens occupying the context after a turn: input + cache writes + cache reads. Pure."""
    used = int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0)
    return {"used": used, "output": int(usage.get("output_tokens") or 0)}


def limits_from_info(info: dict) -> dict | None:
    """5h / 7d utilisation and reset epochs from the CLI's rate_limit_event. Pure."""
    windows = (info or {}).get("unifiedWindows") or {}
    out = {}
    for key in ("five_hour", "seven_day"):
        w = windows.get(key) or {}
        if w.get("utilization") is None:
            continue
        out[key] = {"used_percentage": round(float(w["utilization"]) * 100), "resets_at": w.get("resetsAt")}
    return out or None


def cli_reset_time(info: dict) -> datetime | None:
    """Reset time from a rejecting rate_limit_event (status other than allowed*). Pure."""
    status = str((info or {}).get("status") or "")
    if status.startswith("allowed") or not (info or {}).get("resetsAt"):
        return None
    return datetime.fromtimestamp(int(info["resetsAt"]), tz=timezone.utc)


def session_stats(agent_id: str) -> dict:
    """Cost to date for this agent's chat, today's cost across agents, last model — from sessions.jsonl."""
    path = os.path.join(LOGS_DIR, "sessions.jsonl")
    today = datetime.now(timezone.utc).date().isoformat()
    stats = {"runs": 0, "cost_usd": 0.0, "today_cost_usd": 0.0, "model": None, "limits": _last_limits}
    current_sid = _agent_sessions.get(agent_id)
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                cost = float(e.get("total_cost_usd") or 0)
                if (e.get("ts") or "")[:10] == today:
                    stats["today_cost_usd"] += cost
                if e.get("agent_id") == agent_id and (current_sid is None or e.get("session_id") == current_sid):
                    stats["runs"] += 1
                    stats["cost_usd"] += cost
                    stats["model"] = e.get("model") or stats["model"]
    except OSError:
        pass
    stats["cost_usd"] = round(stats["cost_usd"], 4)
    stats["today_cost_usd"] = round(stats["today_cost_usd"], 4)
    return stats


# ── Previous chats (persistence + resume) ──────────────────────────────────────
# The in-memory maps above are wiped on restart. sessions.jsonl, however, records
# every completed task (agent_id, session_id, is_resume, prompt, result, ts). We
# reconstruct past conversations from it so tabs can auto-restore on startup and
# the UI can list/reopen ("--resume") any prior chat.

def _reconstruct_conversations() -> list[dict]:
    """Rebuild conversation threads from sessions.jsonl, in start order.

    A resumed task extends the thread of the session it resumed (`resumed_from`;
    older rows only have is_resume, and the CLI keeps the session_id on resume);
    anything else starts a new thread. Each thread carries its turns and the
    latest session_id, which is the value to --resume it from.
    """
    path = os.path.join(LOGS_DIR, "sessions.jsonl")
    if not os.path.exists(path):
        return []
    by_sid: dict[str, dict] = {}
    threads: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                agent_id = e.get("agent_id") or "default"
                sid = e.get("session_id")
                cwd = e.get("cwd") or SESSION_CWD
                prompt = (e.get("prompt") or "").strip()
                result = e.get("result") or ""
                ts = e.get("ts")
                target = e["resumed_from"] if "resumed_from" in e else (sid if e.get("is_resume") else None)
                thread = by_sid.get(target) if target else None
                if thread is None:
                    first_line = prompt.splitlines()[0] if prompt else "(no prompt)"
                    thread = {
                        "agent_id": agent_id,
                        "session_id": sid,
                        "title": first_line[:80],
                        "started_ts": ts,
                        "last_ts": ts,
                        "cwd": cwd,
                        "turns": [],
                        "sids": set(),
                        "last_run": {},
                    }
                    threads.append(thread)
                thread["turns"].append({"role": "user", "content": prompt, "ts": ts})
                if result:
                    thread["turns"].append({"role": "assistant", "content": result, "ts": ts})
                if sid:
                    thread["session_id"] = sid
                    thread["cwd"] = cwd
                    thread["sids"].add(sid)
                    thread["last_run"][agent_id] = ts or ""
                    by_sid[sid] = thread
                thread["agent_id"] = agent_id
                thread["last_ts"] = ts
    except OSError as exc:
        logger.error("could not read sessions.jsonl: %s", exc)
        return []
    return threads


def list_conversations() -> list[dict]:
    """Metadata for every past chat, newest activity first (for the picker)."""
    items = [
        {
            "session_id": t["session_id"],
            "agent_id": t["agent_id"],
            "title": t["title"],
            "started_ts": t["started_ts"],
            "last_ts": t["last_ts"],
            "cwd": t["cwd"],
            "turn_count": len(t["turns"]),
        }
        for t in _reconstruct_conversations()
        if t["session_id"]
    ]
    items.sort(key=lambda x: x["last_ts"] or "", reverse=True)
    return items


def open_conversation(agent_id: str, session_id: str) -> list[dict] | None:
    """Point an agent tab at a past chat: set its --resume target and restore its
    turns. Returns the turn list, or None if the session_id is unknown."""
    for t in _reconstruct_conversations():
        if t["session_id"] == session_id:
            _agent_sessions[agent_id] = session_id
            _agent_session_cwd[agent_id] = t["cwd"]
            _conversation_history[agent_id] = list(t["turns"])
            _save_bindings()
            logger.info("Opened past chat | agent=%s session=%s turns=%d",
                        agent_id, session_id, len(t["turns"]))
            return t["turns"]
    return None


def open_local_session(agent_id: str, session_id: str, cwd: str) -> list[dict] | None:
    """Resume a Claude Code session started elsewhere (VS Code, a terminal) in the same folder."""
    import local_sessions

    path = os.path.join(local_sessions.project_dir(cwd), f"{session_id}.jsonl")
    if not os.path.isfile(path):
        return None
    turns = local_sessions.load_local_turns(path)
    _agent_sessions[agent_id] = session_id
    _agent_session_cwd[agent_id] = os.path.abspath(cwd)
    _conversation_history[agent_id] = list(turns)
    _save_bindings()
    logger.info("Opened local Claude Code session | agent=%s session=%s cwd=%s turns=%d",
                agent_id, session_id, cwd, len(turns))
    return turns


def recover_cut_off_runs() -> int:
    """Write a sessions.jsonl row, rebuilt from events.jsonl, for every requested run that has none."""
    done = set()
    try:
        with open(os.path.join(LOGS_DIR, "sessions.jsonl"), encoding="utf-8") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                done.add((e.get("agent_id"), e.get("ts")))
    except OSError:
        pass
    runs: list[dict] = []
    current: dict[str, dict] = {}
    try:
        with open(os.path.join(LOGS_DIR, "events.jsonl"), encoding="utf-8") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                kind, agent_id = e.get("event"), e.get("agent_id")
                if kind == "task_requested":
                    current[agent_id] = {"req": e, "sid": e.get("resume"), "texts": [], "tools": []}
                    runs.append(current[agent_id])
                elif (run := current.get(agent_id)) is None:
                    continue
                elif kind == "system_init" and e.get("session_id"):
                    run["sid"] = e["session_id"]
                elif kind == "text_block":
                    run["texts"].append(e.get("text") or "")
                elif kind == "tool_call":
                    run["tools"].append({k: e.get(k) for k in ("name", "summary", "input")})
    except OSError:
        return 0
    missing = [r for r in runs if (r["req"]["agent_id"], r["req"]["ts"]) not in done]
    for r in missing:
        req, text = r["req"], "\n\n".join(r["texts"])
        _write_jsonl("sessions.jsonl", {
            "ts": req["ts"], "agent_id": req["agent_id"], "session_id": r["sid"],
            "is_resume": bool(req.get("resume")), "resumed_from": req.get("resume"),
            "cwd": req.get("cwd"), "model": req.get("model"), "mode": req.get("mode"),
            "source": req.get("source"), "prompt": req.get("prompt") or "",
            "prompt_len": len(req.get("prompt") or ""), "assistant_text": text,
            "result": text, "result_len": len(text),
            "error": "Run cut off before it finished (agent server stopped); recovered from events.jsonl",
            "tool_call_count": len(r["tools"]), "tools_used": [t["name"] for t in r["tools"]],
            "tool_calls": r["tools"], "exit_code": None, "interrupted": True, "recovered": True,
        })
    if missing:
        logger.warning("Recovered %d cut-off run(s) into sessions.jsonl", len(missing))
    return len(missing)


def _bindings_path() -> str:
    return os.path.join(LOGS_DIR, "agent_sessions.json")


def _save_bindings() -> None:
    """Persist which session each agent is on; sessions.jsonl cannot say once two agents share a session."""
    bound = {a: {"session_id": sid, "cwd": _agent_session_cwd.get(a)} for a, sid in _agent_sessions.items()}
    try:
        _ensure_logs_dir()
        with open(_bindings_path() + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(bound, fh)
        os.replace(_bindings_path() + ".tmp", _bindings_path())
    except OSError as e:
        logger.error("Failed to save agent sessions: %s", e)


def hydrate_state() -> None:
    """On startup, put each agent back on the session it was on, with that session's turns."""
    import local_sessions

    recover_cut_off_runs()
    threads = _reconstruct_conversations()
    try:
        with open(_bindings_path(), encoding="utf-8") as fh:
            bound = json.load(fh)
    except (OSError, ValueError):
        # No file yet: each agent was last on the session of its own latest run.
        latest: dict[str, tuple[str, dict]] = {}
        for t in threads:
            for agent_id, ts in t["last_run"].items():
                if agent_id not in latest or ts >= latest[agent_id][0]:
                    latest[agent_id] = (ts, t)
        bound = {a: {"session_id": t["session_id"], "cwd": t["cwd"]} for a, (_, t) in latest.items()}
    by_sid = {sid: t for t in threads for sid in t["sids"]}
    for agent_id, b in bound.items():
        sid, cwd = b["session_id"], b.get("cwd") or SESSION_CWD
        _agent_sessions[agent_id] = sid
        _agent_session_cwd[agent_id] = cwd
        thread = by_sid.get(sid)
        turns = thread["turns"] if thread else local_sessions.load_local_turns(
            os.path.join(local_sessions.project_dir(cwd), f"{sid}.jsonl"))
        _conversation_history[agent_id] = list(turns)
    _save_bindings()
    if bound:
        logger.info("Hydrated %d agent conversation(s) from disk: %s",
                    len(bound), ", ".join(sorted(bound)))


def is_busy(agent_id: str) -> bool:
    """True while a task for this agent is running or waiting for its lock."""
    return _get_agent_lock(agent_id).locked()


def stop_run(agent_id: str) -> bool:
    """Kill the agent's running claude CLI process; False if none is running."""
    proc = _procs.get(agent_id)
    if proc is None or proc.returncode is not None:
        return False
    _stop_requested.add(agent_id)
    proc.kill()
    logger.info("Stop requested | agent=%s pid=%s", agent_id, proc.pid)
    return True


def _get_agent_lock(agent_id: str) -> asyncio.Lock:
    """Return the (lazily created) lock that serialises tasks for one agent."""
    lock = _agent_locks.get(agent_id)
    if lock is None:
        lock = asyncio.Lock()
        _agent_locks[agent_id] = lock
    return lock


# Tool name → human-readable label for the UI feed
_TOOL_LABELS = {
    "Write":      "Writing",
    "Edit":       "Editing",
    "MultiEdit":  "Editing",
    "Read":       "Reading",
    "Bash":       "Running",
    "Glob":       "Searching",
    "Grep":       "Searching",
    "LS":         "Listing",
    "WebFetch":   "Fetching",
    "WebSearch":  "Searching web",
    "TodoWrite":  "Updating todos",
    "Task":       "Spawning agent",
}


# ── Logging helpers ───────────────────────────────────────────────────────────

def _ensure_logs_dir() -> None:
    os.makedirs(LOGS_DIR, exist_ok=True)


def _write_jsonl(filename: str, entry: dict) -> None:
    _ensure_logs_dir()
    path = os.path.join(LOGS_DIR, filename)
    try:
        if filename == "events.jsonl" and os.path.exists(path) and os.path.getsize(path) > EVENTS_ROTATE_BYTES:
            os.replace(path, path.replace(".jsonl", f".{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.jsonl"))
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as e:
        logger.error("Failed to write log %s: %s", filename, e)


async def _write_jsonl_async(filename: str, entry: dict) -> None:
    """Async wrapper: run the blocking JSONL append in a worker thread."""
    await asyncio.to_thread(_write_jsonl, filename, entry)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now_ms() -> float:
    return time.monotonic() * 1000


def _idle_timeout_s() -> float:
    """Inactivity timeout for subprocess stdout reads (env-overridable)."""
    raw = os.environ.get("CLAUDE_IDLE_TIMEOUT_S", "")
    if not raw:
        return _DEFAULT_IDLE_TIMEOUT_S
    try:
        return float(raw)
    except ValueError:
        logger.warning(
            "Invalid CLAUDE_IDLE_TIMEOUT_S=%r — using default %.0fs",
            raw, _DEFAULT_IDLE_TIMEOUT_S,
        )
        return _DEFAULT_IDLE_TIMEOUT_S


async def _drain_stderr(stderr: asyncio.StreamReader, chunks: list[bytes]) -> None:
    """Continuously read stderr so the child never blocks on a full pipe."""
    try:
        while True:
            chunk = await stderr.read(_STDERR_CHUNK_SIZE)
            if not chunk:
                return
            chunks.append(chunk)
    except (OSError, ValueError) as e:
        logger.error("stderr drain failed: %s", e)


# ── Tool summariser ───────────────────────────────────────────────────────────

def _summarise_tool(name: str, inp: dict) -> str:
    label = _TOOL_LABELS.get(name, name)
    if name in ("Write", "Edit", "MultiEdit", "Read"):
        path = inp.get("file_path") or inp.get("path") or ""
        return f"{label} {path}"
    if name == "Bash":
        cmd = inp.get("command", "")
        return f"{label}: {cmd[:80]}"
    if name in ("Glob", "Grep"):
        pattern = inp.get("pattern") or inp.get("regex", "")
        return f"{label}: {pattern}"
    if name == "WebFetch":
        return f"{label}: {inp.get('url', '')[:60]}"
    if name == "WebSearch":
        return f"{label}: {inp.get('query', '')}"
    return label


# ── Main streaming function ───────────────────────────────────────────────────

async def stream_task(prompt: str, agent_id: str = "default", model: str = "sonnet", mode: str = _DEFAULT_MODE, cwd: str | None = None, source: str = "phone", origin: str | None = None) -> AsyncIterator[dict]:
    """
    Run Claude Code non-interactively and yield UI-ready events:

      {"type": "tool",  "name": str, "summary": str, "input": dict}
      {"type": "text",  "content": str}
      {"type": "done",  "result": str}
      {"type": "error", "message": str}

    Conversation history is maintained automatically via --resume <session_id>.

    `mode` is one of _PERMISSION_MODES ("auto", "acceptEdits", "plan"); it maps
    to the CLI's --permission-mode. "plan" is read-only and skips session
    persistence so a planning turn never pollutes the conversation.

    `cwd` (absolute, already validated by the caller) is where the CLI runs and
    what the system prompt calls the project root; defaults to SESSION_CWD.

    `origin` is the client a queued prompt came from (`source` is then "queue");
    it selects the system prompt.

    Tasks that target the same agent_id are serialised via a per-agent lock so
    concurrent requests cannot corrupt session state.
    """
    if mode not in _PERMISSION_MODES:
        mode = _DEFAULT_MODE
    queue: asyncio.Queue = asyncio.Queue()
    lock = _get_agent_lock(agent_id)
    live = LiveRun(prompt)
    _live_runs[agent_id] = live
    if lock.locked():
        # A previous run in this terminal is still finishing; say so instead of going quiet.
        waiting = {"type": "status", "message": "Waiting for the previous run in this terminal to finish…"}
        live.add(waiting)
        queue.put_nowait(waiting)

    async def pump() -> None:
        # Runs to completion even if the SSE consumer disconnects (e.g. the web
        # app redeploys itself mid-task, or a phone locks its screen), so Claude
        # finishes and the turn is recorded; clients re-attach via /task/live.
        async with lock:
            try:
                async for event in _stream_task_impl(prompt, agent_id, model, mode, cwd or SESSION_CWD, source, origin or source):
                    if event.get("type") == "rate_limited" and source != "queue":
                        event = await _queue_after_limit(event, prompt, agent_id, model, cwd or SESSION_CWD, source, mode)
                    live.add(event)
                    queue.put_nowait(event)
            except Exception as exc:
                logger.exception("stream_task pump failed")
                err = {"type": "error", "message": str(exc)}
                live.add(err)
                queue.put_nowait(err)
            finally:
                live.finish()
                if started := _run_started.pop(agent_id, None):
                    _save_transcript(started, live.events)
                queue.put_nowait(None)

    task = asyncio.create_task(pump())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    while True:
        event = await queue.get()
        if event is None:
            return
        yield event


async def _queue_after_limit(event: dict, prompt: str, agent_id: str, model: str, cwd: str, source: str, mode: str) -> dict:
    """Queue the prompt for after the reset (the queue's own runs requeue themselves)."""
    try:
        reset_at = datetime.fromisoformat(event.get("reset_at"))
    except (TypeError, ValueError):
        reset_at = datetime.now(timezone.utc)
    entry = await rl.handle_limit_hit(reset_at, prompt, agent_id, model, cwd, source, mode)
    return {**event, "queued_id": entry["id"], "queued": len(rl.get_state().queue)}


async def _stream_task_impl(prompt: str, agent_id: str, model: str, mode: str, cwd: str, source: str = "phone", origin: str = "phone") -> AsyncIterator[dict]:
    plan_mode = mode == "plan"
    session_id = None if plan_mode else _agent_sessions.get(agent_id)
    if session_id and _agent_session_cwd.get(agent_id, SESSION_CWD) != cwd:
        logger.info("Agent %s moved to %s — starting a fresh session", agent_id, cwd)
        session_id = None
    is_resume = session_id is not None
    resumed_from = session_id
    task_start_ms = _now_ms()
    task_start_ts = _now_iso()
    if not plan_mode:
        _run_started[agent_id] = task_start_ts

    model_id = _MODELS.get(model, _MODELS["sonnet"])
    cmd = [
        "claude", "--print",
        "--output-format", "stream-json",
        "--verbose",
        "--permission-mode", _PERMISSION_MODES.get(mode, "bypassPermissions"),
        "--model", model_id,
        "--system-prompt", _system_prompt(cwd, origin),
    ]
    if session_id:
        cmd += ["--resume", session_id]

    if plan_mode:
        prompt = (
            "PLAN MODE: Do NOT write any files, run any commands, or make any changes. "
            "Do NOT use Write, Edit, MultiEdit, or Bash tools under any circumstances. "
            "You may use Read, Glob, and Grep only if you need to understand the codebase. "
            "Respond with a detailed step-by-step implementation plan as plain text, then stop.\n\n"
            f"Task: {prompt}"
        )

    logger.info(
        "Task start | agent=%s session=%s resume=%s prompt=%r",
        agent_id, session_id, is_resume, prompt[:80],
    )
    # The prompt is on disk before the CLI is even spawned, so nothing is lost
    # to a crash, a missing binary or a killed process.
    request_log = {
        "ts": task_start_ts, "agent_id": agent_id, "event": "task_requested",
        "prompt": prompt, "model": model_id, "mode": mode, "cwd": cwd, "source": source,
        "resume": session_id,
    }
    await _write_jsonl_async("events.jsonl", request_log)

    # ── Per-task accumulators ─────────────────────────────────────────────
    tool_calls: list[dict] = []          # {name, summary, input, ts_ms}
    text_blocks: list[str] = []
    first_tool_ms: float | None = None
    first_text_ms: float | None = None
    system_init_ms: float | None = None   # when system event fired
    raw_event_count = 0
    result_text = ""
    total_cost_usd: float | None = None
    usage: dict = {}
    cli_reset_at: datetime | None = None
    num_turns: int | None = None
    duration_api_ms: float | None = None
    timed_out = False

    # Track last tool call timestamp to measure tool execution time
    last_tool_call_ts: dict[str, float] = {}   # tool_use_id → ts_ms
    # Track tool_use_id → tool name so results can be matched to calls
    tool_id_to_name: dict[str, str] = {}        # tool_use_id → name
    # Mirror of tool_calls enriched with exec_ms after result arrives
    _tool_analytics: list[dict] = []            # for analytics.record_session()

    # ── Spawn subprocess ──────────────────────────────────────────────────
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            limit=10 * 1024 * 1024,  # 10 MB — Claude's stream-json lines can exceed the 64 KB default
        )
    except FileNotFoundError:
        err_event = {"type": "error", "message": "claude CLI not found — is Claude Code installed?"}
        await _write_jsonl_async("events.jsonl", {
            "ts": task_start_ts, "agent_id": agent_id, "event": "spawn_failed",
            "error": err_event["message"],
        })
        await _write_jsonl_async("sessions.jsonl", {
            "ts": task_start_ts, "agent_id": agent_id, "session_id": session_id,
            "is_resume": is_resume, "resumed_from": session_id, "cwd": cwd, "model": model_id, "mode": mode,
            "source": source, "prompt": prompt, "prompt_len": len(prompt), "result": "",
            "result_len": 0, "error": err_event["message"], "exit_code": None,
            "tool_call_count": 0, "total_ms": 0, "num_turns": None, "total_cost_usd": None,
        })
        yield err_event
        return

    # Drain stderr concurrently so the child can never deadlock on a full
    # stderr pipe while we are still reading stdout.
    _procs[agent_id] = proc
    _stop_requested.discard(agent_id)
    stderr_chunks: list[bytes] = []
    stderr_task = asyncio.create_task(_drain_stderr(proc.stderr, stderr_chunks))

    idle_timeout = _idle_timeout_s()

    try:
        spawn_ms = _now_ms() - task_start_ms
        logger.info("Subprocess spawned in %.0f ms (PID %s)", spawn_ms, proc.pid)

        await _write_jsonl_async("events.jsonl", {
            "ts": task_start_ts,
            "agent_id": agent_id,
            "event": "task_start",
            "session_id": session_id,
            "is_resume": is_resume,
            "prompt": prompt,
            "prompt_len": len(prompt),
            "spawn_ms": round(spawn_ms, 1),
        })

        proc.stdin.write(prompt.encode())
        await proc.stdin.drain()
        proc.stdin.close()

        # ── Read stream ───────────────────────────────────────────────────
        run_error: str | None = None
        # A resumed session with a background task can emit an early result and then keep
        # going; the run is only done once stdout closes, with the last result seen.
        final_events: list[dict] = []
        try:
          while True:
              try:
                  # A tool call in flight (a long build, a test run) may be silent for any length of time.
                  raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=None if last_tool_call_ts else idle_timeout)
              except asyncio.TimeoutError:
                  timed_out = True
                  timeout_msg = (
                      f"Claude produced no output for {idle_timeout:.0f}s — task aborted"
                  )
                  logger.error(
                      "Idle timeout | agent=%s pid=%s timeout_s=%.0f",
                      agent_id, proc.pid, idle_timeout,
                  )
                  proc.kill()
                  await proc.wait()
                  await _write_jsonl_async("events.jsonl", {
                      "ts": _now_iso(), "agent_id": agent_id,
                      "event": "idle_timeout", "timeout_s": idle_timeout,
                  })
                  yield {"type": "error", "message": timeout_msg}
                  break

              if not raw_line:
                  break

              line = raw_line.decode(errors="replace").strip()
              if not line:
                  continue

              try:
                  event = json.loads(line)
              except json.JSONDecodeError:
                  await _write_jsonl_async("events.jsonl", {
                      "ts": _now_iso(), "agent_id": agent_id,
                      "event": "parse_error", "raw": line[:200],
                  })
                  continue

              raw_event_count += 1
              event_type = event.get("type")
              elapsed_ms = round(_now_ms() - task_start_ms, 1)

              # Save session_id for future --resume (skip in plan mode — keeps context clean)
              if not plan_mode and "session_id" in event and event["session_id"]:
                  new_sid = event["session_id"]
                  if new_sid != session_id:
                      _agent_sessions[agent_id] = new_sid
                      _agent_session_cwd[agent_id] = cwd
                      _save_bindings()
                      session_id = new_sid

              # ── system init ──────────────────────────────────────────────
              if event_type == "system" and event.get("subtype") == "init":
                  model = event.get("model", "")
                  tools_available = len(event.get("tools", []))
                  system_init_ms = elapsed_ms
                  logger.info("Claude init | model=%s tools=%d", model, tools_available)
                  await _write_jsonl_async("events.jsonl", {
                      "ts": _now_iso(), "agent_id": agent_id,
                      "event": "system_init", "model": model, "session_id": session_id,
                      "tools_available": tools_available,
                      "elapsed_ms": elapsed_ms,
                  })
                  yield {
                      "type": "status",
                      "message": f"Ready ({model.replace('claude-', '')} · {tools_available} tools)",
                      "elapsed_ms": round(elapsed_ms),
                  }
                  yield {
                      "type": "meta",
                      "model": model,
                      "session_id": event.get("session_id") or session_id,
                      "context_window": event.get("context_window") or CONTEXT_WINDOW,
                      "cwd": cwd,
                  }

              # ── assistant turn ───────────────────────────────────────────
              elif event_type == "assistant":
                  content = event.get("message", {}).get("content", [])
                  msg_usage = event.get("message", {}).get("usage", {})

                  for block in content:
                      btype = block.get("type")

                      if btype == "tool_use":
                          name = block.get("name", "")
                          inp = block.get("input") or {}
                          tool_use_id = block.get("id", "")
                          summary = _summarise_tool(name, inp)

                          if first_tool_ms is None:
                              first_tool_ms = elapsed_ms

                          tool_entry = {
                              "name": name,
                              "summary": summary,
                              "input": inp,
                              "tool_use_id": tool_use_id,
                              "elapsed_ms": elapsed_ms,
                          }
                          tool_calls.append(tool_entry)
                          last_tool_call_ts[tool_use_id] = _now_ms()
                          tool_id_to_name[tool_use_id] = name
                          # Start analytics record (exec_ms filled in on result)
                          _tool_analytics.append({
                              "ts": _now_iso(),
                              "name": name,
                              "elapsed_ms": elapsed_ms,
                              "input": inp,
                              "tool_use_id": tool_use_id,
                              "exec_ms": None,
                              "is_error": False,
                          })

                          logger.info("Tool call | %s | %s", name, summary)
                          await _write_jsonl_async("events.jsonl", {
                              "ts": _now_iso(), "agent_id": agent_id,
                              "event": "tool_call", **tool_entry,
                          })

                          yield {
                              "type": "tool",
                              "name": name,
                              "summary": summary,
                              "input": inp,
                              "tool_use_id": tool_use_id,
                              "elapsed_ms": round(elapsed_ms),
                          }

                          # Emit inline image event when an image file is written
                          if name == "Write":
                              file_path = inp.get("file_path", "")
                              if os.path.splitext(file_path)[1].lower() in _IMAGE_EXTS:
                                  yield {
                                      "type": "image",
                                      "path": file_path,
                                      "url": f"/image?path={urllib.parse.quote(file_path)}",
                                  }

                          # Emit todos panel update for TodoWrite
                          if name == "TodoWrite":
                              todos = inp.get("todos", [])
                              if todos:
                                  yield {"type": "todos", "items": todos}

                      elif btype == "thinking":
                          thought = (block.get("thinking") or "").strip()
                          if thought:
                              await _write_jsonl_async("events.jsonl", {
                                  "ts": _now_iso(), "agent_id": agent_id,
                                  "event": "thinking", "content": thought,
                              })
                              yield {"type": "thinking", "content": thought[:6000]}

                      elif btype == "text":
                          text = block.get("text", "").strip()
                          if text:
                              if first_text_ms is None:
                                  first_text_ms = elapsed_ms
                              text_blocks.append(text)
                              await _write_jsonl_async("events.jsonl", {
                                  "ts": _now_iso(), "agent_id": agent_id,
                                  "event": "text_block",
                                  "text": text,
                                  "length": len(text),
                                  "elapsed_ms": elapsed_ms,
                              })
                              yield {"type": "text", "content": text}

                  # Log token usage from assistant turn if present
                  if msg_usage:
                      await _write_jsonl_async("events.jsonl", {
                          "ts": _now_iso(), "agent_id": agent_id,
                          "event": "turn_usage", "usage": msg_usage,
                          "elapsed_ms": elapsed_ms,
                      })
                      yield {"type": "context", **context_usage(msg_usage)}

              # ── user turn (tool results) ──────────────────────────────────
              elif event_type == "user":
                  content = event.get("message", {}).get("content", [])
                  for block in content:
                      if block.get("type") == "tool_result":
                          tool_use_id = block.get("tool_use_id", "")
                          is_error = block.get("is_error", False)
                          result_content = block.get("content", "")
                          result_content_full = result_content if result_content else ""

                          exec_ms = None
                          if tool_use_id in last_tool_call_ts:
                              exec_ms = round(_now_ms() - last_tool_call_ts.pop(tool_use_id), 1)

                          tool_name = tool_id_to_name.get(tool_use_id, "")

                          # Back-fill exec_ms + is_error on the analytics record
                          for ta in _tool_analytics:
                              if ta.get("tool_use_id") == tool_use_id:
                                  ta["exec_ms"] = exec_ms
                                  ta["is_error"] = is_error
                                  break
                          logger.info(
                              "Tool result | id=%s name=%s error=%s exec_ms=%s",
                              tool_use_id[:8], tool_name, is_error, exec_ms,
                          )
                          await _write_jsonl_async("events.jsonl", {
                              "ts": _now_iso(), "agent_id": agent_id,
                              "event": "tool_result",
                              "tool_use_id": tool_use_id,
                              "tool_name": tool_name,
                              "is_error": is_error,
                              "result_content": result_content_full,
                              "exec_ms": exec_ms,
                              "elapsed_ms": elapsed_ms,
                          })

                          # Every tool's result reaches the UI (Claude Code shows the ⎿ line for all of them).
                          if isinstance(result_content, list):
                              content_str = "\n".join(
                                  b.get("text", "") for b in result_content if isinstance(b, dict) and b.get("type") == "text"
                              )
                          elif isinstance(result_content, str):
                              content_str = result_content
                          else:
                              content_str = ""
                          yield {
                              "type": "tool_result",
                              "tool_use_id": tool_use_id,
                              "name": tool_name,
                              "content": content_str[:TOOL_RESULT_CHARS],
                              "truncated": len(content_str) > TOOL_RESULT_CHARS,
                              "is_error": is_error,
                          }

              # ── rate limit ────────────────────────────────────────────────
              elif event_type == "rate_limit_event":
                  info = event.get("rate_limit_info", {})
                  logger.info(
                      "Rate limit | status=%s type=%s overage=%s",
                      info.get("status"), info.get("rateLimitType"), info.get("overageStatus"),
                  )
                  await _write_jsonl_async("events.jsonl", {
                      "ts": _now_iso(), "agent_id": agent_id,
                      "event": "rate_limit", "info": info,
                      "elapsed_ms": elapsed_ms,
                  })
                  cli_reset_at = cli_reset_time(info) or cli_reset_at
                  limits = limits_from_info(info)
                  if limits:
                      global _last_limits
                      _last_limits = limits
                      yield {"type": "limits", **limits}

              # ── final result ──────────────────────────────────────────────
              elif event_type == "result":
                  result_text = event.get("result", "")
                  total_cost_usd = event.get("total_cost_usd")
                  usage = event.get("usage", {})
                  num_turns = event.get("num_turns")
                  duration_api_ms = event.get("duration_api_ms")
                  is_error = event.get("subtype") == "error" or event.get("is_error", False)

                  if is_error:
                      if rl.is_rate_limit_message(result_text):
                          reset_at = cli_reset_at or rl.extract_reset_time(result_text)
                          yield {
                              "type": "rate_limited",
                              "reset_at": reset_at.isoformat(),
                              "message": result_text,
                          }
                      else:
                          yield {"type": "error", "message": result_text}
                  else:
                      final_events = [{"type": "done", "result": result_text}]
                      if total_cost_usd is not None or usage:
                          final_events.append({
                              "type": "usage",
                              "total_cost_usd": total_cost_usd,
                              "input_tokens": usage.get("input_tokens"),
                              "output_tokens": usage.get("output_tokens"),
                              "num_turns": num_turns,
                          })

          if not timed_out:
              for final in final_events:
                  yield final

        except Exception as exc:  # noqa: BLE001 - keep the prompt/response log complete
            run_error = f"{type(exc).__name__}: {exc}"
            logger.exception("stream read failed")
            yield {"type": "error", "message": run_error}

        # ── Post-stream ───────────────────────────────────────────────────
        await stderr_task
        stderr_text = b"".join(stderr_chunks).decode(errors="replace").strip()
        if stderr_text:
            logger.warning("Claude stderr: %s", stderr_text[:500])
            await _write_jsonl_async("events.jsonl", {
                "ts": _now_iso(), "agent_id": agent_id,
                "event": "stderr", "text": stderr_text[:500],
            })

        await proc.wait()
        exit_code = proc.returncode
        total_ms = round(_now_ms() - task_start_ms, 1)
        interrupted = agent_id in _stop_requested

        # Handle unexpected exit (idle timeout already yielded its own error)
        if exit_code != 0 and not result_text and not timed_out:
            if interrupted:
                yield {"type": "error", "message": "Stopped by user"}
            elif rl.is_rate_limit_message(stderr_text):
                reset_at = cli_reset_at or rl.extract_reset_time(stderr_text)
                yield {
                    "type": "rate_limited",
                    "reset_at": reset_at.isoformat(),
                    "message": stderr_text or "Claude usage limit reached",
                }
            else:
                if "No conversation found" in stderr_text:
                    _agent_sessions.pop(agent_id, None)
                    _agent_session_cwd.pop(agent_id, None)
                    _save_bindings()
                    stderr_text += " — the saved session is gone; the next prompt starts a fresh one"
                err_msg = f"Claude exited with code {exit_code}: {stderr_text[:260]}"
                logger.error(err_msg)
                yield {"type": "error", "message": err_msg}

        # ── Write session summary ─────────────────────────────────────────
        session_summary = {
            "ts": task_start_ts,
            "agent_id": agent_id,
            "session_id": session_id,
            "is_resume": is_resume,
            "resumed_from": resumed_from,
            "cwd": cwd,
            "model": model_id,
            "mode": mode,
            "source": source,
            "prompt": prompt,
            "prompt_len": len(prompt),
            "assistant_text": "\n\n".join(text_blocks),
            "error": run_error,
            # Timing
            "total_ms": total_ms,
            "duration_api_ms": duration_api_ms,
            "system_init_ms": system_init_ms,
            "first_tool_ms": first_tool_ms,
            "inference_ms": round(first_tool_ms - system_init_ms, 1) if first_tool_ms and system_init_ms else None,
            "first_text_ms": first_text_ms,
            # Tool calls
            "tool_call_count": len(tool_calls),
            "tools_used": [t["name"] for t in tool_calls],
            "tool_calls": tool_calls,
            # Output
            "result_len": len(result_text),
            "result": result_text,
            "text_block_count": len(text_blocks),
            "num_turns": num_turns,
            # Cost / tokens
            "total_cost_usd": total_cost_usd,
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "cache_read_tokens": usage.get("cache_read_input_tokens"),
            "cache_creation_tokens": usage.get("cache_creation_input_tokens"),
            # Process
            "exit_code": exit_code,
            "raw_event_count": raw_event_count,
            "had_stderr": bool(stderr_text),
            "timed_out": timed_out,
            "interrupted": interrupted,
        }
        await _write_jsonl_async("sessions.jsonl", session_summary)

        # Persist to analytics DB (best-effort, off the event loop)
        await asyncio.to_thread(analytics.record_session, session_summary, _tool_analytics)

        # Append to in-memory conversation history (skip for plan mode)
        if not plan_mode:
            turns = _conversation_history.setdefault(agent_id, [])
            turns.append({"role": "user", "content": prompt, "ts": task_start_ts})
            if result_text:
                turns.append({"role": "assistant", "content": result_text, "ts": _now_iso(), "model": model_id})

        logger.info(
            "Task done | agent=%s total_ms=%.0f tools=%d turns=%s cost=$%.4f exit=%s",
            agent_id, total_ms, len(tool_calls), num_turns,
            total_cost_usd or 0, exit_code,
        )

    finally:
        _procs.pop(agent_id, None)
        _stop_requested.discard(agent_id)
        # Never orphan the subprocess: kill it if the generator is closed
        # early (client disconnect / GeneratorExit) or an exception escapes.
        if proc.returncode is None:
            logger.warning("Killing orphaned claude subprocess (PID %s)", proc.pid)
            proc.kill()
            await proc.wait()
        if not stderr_task.done():
            stderr_task.cancel()
            try:
                await stderr_task
            except asyncio.CancelledError:
                pass


def reset_session(agent_id: str) -> None:
    """Clear stored session_id and conversation history for a fresh start."""
    _agent_sessions.pop(agent_id, None)
    _agent_session_cwd.pop(agent_id, None)
    _conversation_history.pop(agent_id, None)
    _save_bindings()
    logger.info("Session reset for agent_id=%r", agent_id)
    _write_jsonl("events.jsonl", {
        "ts": _now_iso(), "agent_id": agent_id, "event": "session_reset",
    })
