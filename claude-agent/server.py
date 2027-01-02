import asyncio
import base64
import json
import logging
import os
import re
import secrets
import subprocess
import time
from contextlib import asynccontextmanager
from typing import Annotated

from dotenv import load_dotenv
load_dotenv()

from fastapi import Depends, FastAPI, HTTPException, Path, Request, Response
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import analytics
import claude_session as cs
import persona_routes
import rate_limit as rl
import repos
import shells

# Browsable/containment root for the file Explorer and file endpoints.
# Defaults to the repo root (parent of claude-agent); override with AGENT_WORKSPACE
# to expose a wider tree (e.g. the whole code directory).
WORKSPACE_ROOT = os.path.abspath(os.environ.get("AGENT_WORKSPACE") or os.path.join(os.path.dirname(__file__), ".."))
from tools.filesystem import read_file as _read_file

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


_LOGS_DIR = os.environ.get("AGENT_LOGS_DIR") or os.path.join(os.path.dirname(__file__), "logs")


@asynccontextmanager
async def lifespan(app: FastAPI):
    analytics.init_db(_LOGS_DIR)
    cs.hydrate_state()  # restore each agent's latest chat from disk (survives restarts)
    rl.resume()
    if not os.environ.get("AGENT_API_KEY"):
        logger.warning(
            "AGENT_API_KEY is not set — API endpoints only answer loopback clients. "
            "Set AGENT_API_KEY to allow the phone/tailnet with a bearer token."
        )
    yield


app = FastAPI(lifespan=lifespan)


# ── Auth (bearer token; loopback-only without one) ────────────────────────────────────────────────

_TOKEN_COOKIE = "agent_token"
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


async def require_token(request: Request, response: Response) -> None:
    """Require AGENT_API_KEY as a bearer header, ?token= or cookie; without a key, loopback only."""
    api_key = os.environ.get("AGENT_API_KEY", "")
    if not api_key:
        if request.client and request.client.host in _LOOPBACK:
            return
        raise HTTPException(status_code=401, detail="Remote access needs AGENT_API_KEY set on the server")

    supplied = ""
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        supplied = auth_header[len("bearer "):].strip()
    supplied = supplied or request.query_params.get("token", "") or request.cookies.get(_TOKEN_COOKIE, "")

    if not supplied or not secrets.compare_digest(supplied.encode(), api_key.encode()):
        raise HTTPException(status_code=401, detail="Invalid or missing API token")
    # <img>/<iframe> loads cannot send the bearer header; the cookie lets them through.
    if request.cookies.get(_TOKEN_COOKIE) != api_key:
        response.set_cookie(_TOKEN_COOKIE, api_key, httponly=True, samesite="strict", max_age=400 * 86400)


_PROTECTED = [Depends(require_token)]

app.include_router(persona_routes.router, dependencies=_PROTECTED)

app.mount(
    "/static",
    StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")),
    name="static",
)


@app.get("/")
async def root():
    return RedirectResponse(url="/static/index.html")


KEEPALIVE_SECONDS = 15.0


async def _with_keepalive(stream, every: float):
    """Yield the stream's events, and None whenever `every` seconds pass without one."""
    it = stream.__aiter__()
    pending = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(it.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=every)
            if not done:
                yield None
                continue
            try:
                event = pending.result()
            except StopAsyncIteration:
                return
            pending = None
            yield event
    finally:
        # A cancelled in-flight read ends the generator itself; aclose() is only safe when none is in flight.
        if pending is None:
            await it.aclose()
        else:
            pending.cancel()


class TaskRequest(BaseModel):
    prompt: str
    agent_id: str = "default"
    model: str = "opus"  # haiku | sonnet | opus | fable
    mode: str = "auto"   # auto | acceptEdits | plan
    plan_mode: bool = False  # legacy alias; when true, forces mode="plan"
    cwd: str | None = None   # workspace-relative folder Claude runs in (default AGENT_HOME)
    source: str = "phone"    # phone | dashboard — recorded with every prompt/response
    defer: bool = False      # queue instead of running now
    max_usage: int | None = Field(default=None, ge=1, le=100)  # only run while 5h and 7d usage are both under this %
    quiet: bool = False      # queued prompt emails only when it fails


class ResetMemoryRequest(BaseModel):
    agent_id: str


@app.post("/task", dependencies=_PROTECTED)
async def run_task(request: TaskRequest):
    """Stream Claude's work as SSE. Each event is 'data: <json>\\n\\n'."""
    if not request.prompt.strip():
        raise HTTPException(status_code=400, detail="Prompt cannot be empty")

    agent_id = request.agent_id.strip() or "default"
    mode = "plan" if request.plan_mode else request.mode
    task_kwargs = {"source": (request.source or "phone")[:32]}
    cwd = cs.SESSION_CWD
    if request.cwd:
        cwd = _resolve_workspace_path(request.cwd, outside_status=403)
        if not os.path.isdir(cwd):
            raise HTTPException(status_code=404, detail="cwd is not a directory")
        task_kwargs["cwd"] = cwd

    state = rl.get_state()
    if state.is_limited or request.defer:
        entry = state.enqueue(request.prompt, agent_id, request.model, cwd, max_usage=request.max_usage, source=task_kwargs["source"], mode=mode, quiet=request.quiet)
        logger.info("Queued | agent=%s position=%d cap=%s prompt=%r", agent_id, len(state.queue), request.max_usage, request.prompt[:60])
        if not state.is_limited:
            rl.kick()
        return {
            "queued": True, "id": entry["id"], "position": len(state.queue), "max_usage": request.max_usage,
            "is_limited": state.is_limited, "reset_at": state.to_dict()["reset_at"],
        }

    async def event_stream():
        t0 = time.monotonic()
        event_count = 0
        logger.info("Request | agent=%s mode=%s prompt=%r", agent_id, mode, request.prompt[:60])
        try:
            async for event in _with_keepalive(cs.stream_task(request.prompt, agent_id, request.model, mode, **task_kwargs), KEEPALIVE_SECONDS):
                if event is None:
                    # SSE comment: keeps proxies (Node's fetch drops a body silent for 5 min) and
                    # browsers from giving up while Claude is inside a long tool call.
                    yield ": keepalive\n\n"
                    continue
                event_count += 1
                yield f"data: {json.dumps(event)}\n\n"
        except Exception as exc:
            logger.error("stream_task error: %s", exc)
            yield f"data: {json.dumps({'type': 'error', 'message': str(exc)})}\n\n"
        finally:
            elapsed = round((time.monotonic() - t0) * 1000)
            logger.info("Request done | agent=%s events=%d elapsed_ms=%d", agent_id, event_count, elapsed)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@app.get("/logs/tasks", dependencies=_PROTECTED)
async def logs_tasks(limit: int = 50, source: str | None = None):
    """Recent prompt/response records from logs/sessions.jsonl, newest first."""
    def read():
        path = os.path.join(cs.LOGS_DIR, "sessions.jsonl")
        rows = []
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        e = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if source and e.get("source") != source:
                        continue
                    rows.append({k: e.get(k) for k in (
                        "ts", "agent_id", "session_id", "source", "model", "mode", "cwd",
                        "prompt", "result", "assistant_text", "error", "exit_code",
                        "tool_call_count", "total_ms", "total_cost_usd")})
        except OSError:
            return []
        return rows[::-1][: max(1, min(limit, 500))]
    return {"tasks": await asyncio.to_thread(read)}


@app.post("/task/stop/{agent_id}", dependencies=_PROTECTED)
async def stop_task(agent_id: str):
    """Kill the agent's running Claude process; the run then records itself as interrupted."""
    return {"stopped": cs.stop_run(agent_id)}


@app.get("/config", dependencies=_PROTECTED)
async def get_config():
    return {"session_cwd": cs.SESSION_CWD, "workspace": WORKSPACE_ROOT}


def _layout_path() -> str:
    return os.path.join(_LOGS_DIR, "workspace_layout.json")


@app.get("/workspace/layout", dependencies=_PROTECTED)
async def get_layout():
    """The dashboard workbench's layout, shared by every device; null until one saves."""
    try:
        with open(_layout_path()) as f:
            return {"layout": json.load(f)}
    except (FileNotFoundError, json.JSONDecodeError):
        return {"layout": None}


@app.post("/workspace/layout", dependencies=_PROTECTED)
async def put_layout(request: Request):
    layout = await request.json()
    if not isinstance(layout, dict):
        raise HTTPException(status_code=400, detail="Layout must be an object")
    tmp = _layout_path() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(layout, f)
    os.replace(tmp, _layout_path())
    return {"ok": True}


@app.get("/task/live/{agent_id}", dependencies=_PROTECTED)
async def task_live(agent_id: str, since: int = 0):
    """Re-attach to a run that is still going (or just finished): replay events from `since`, then follow."""
    live = cs.get_live_run(agent_id)
    if live is None:
        return Response(status_code=204)

    async def follow():
        idx = max(0, since)
        while True:
            changed = live.changed
            events, done = live.snapshot()
            while idx < len(events):
                yield f"data: {json.dumps(events[idx])}\n\n"
                idx += 1
            if done:
                return
            try:
                await asyncio.wait_for(changed.wait(), timeout=KEEPALIVE_SECONDS)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"

    return StreamingResponse(follow(), media_type="text/event-stream")


@app.get("/rate_limit_status")
async def rate_limit_status():
    """Return current rate-limit state so the UI can show a countdown."""
    return rl.get_state().to_dict()


@app.get("/queue", dependencies=_PROTECTED)
async def get_queue():
    state = rl.get_state()
    queue = [{**e, "blocked_until": (b := rl.blocked_until(e)) and b.isoformat()} for e in state.queue]
    return {**state.to_dict(), "queue": queue}


@app.delete("/queue/{entry_id}", dependencies=_PROTECTED)
async def delete_queued(entry_id: str):
    if not rl.get_state().remove(entry_id):
        raise HTTPException(status_code=404, detail="Not queued")
    return {"ok": True}


class QueueCaps(BaseModel):
    max_five_hour: int | None = Field(default=None, ge=1, le=100)  # None: the cap it was queued with
    max_seven_day: int | None = Field(default=None, ge=1, le=100)


@app.patch("/queue/{entry_id}", dependencies=_PROTECTED)
async def update_queued(entry_id: str, caps: QueueCaps):
    entry = rl.get_state().set_caps(entry_id, caps.max_five_hour, caps.max_seven_day)
    if entry is None:
        raise HTTPException(status_code=404, detail="Not queued")
    rl.kick()  # A raised cap may let it run now.
    return {**entry, "blocked_until": (b := rl.blocked_until(entry)) and b.isoformat()}


@app.get("/history/{agent_id}", dependencies=_PROTECTED)
async def get_history(agent_id: str, events: bool = False):
    live = cs.get_live_run(agent_id)
    return {
        # events: each prompt also carries what its run streamed, so a client can redraw the run as it looked live.
        "history": await asyncio.to_thread(cs.history_with_events, agent_id) if events else cs.get_history(agent_id),
        "stats": await asyncio.to_thread(cs.session_stats, agent_id),
        # Prompt of the run still in flight, so a page loaded mid-run can attach to it.
        "running": live.prompt if live and not live.done else None,
    }


RECAP_PROMPT = ('The user stepped away from this Claude Code session and is back. From the transcript, return ONLY JSON: '
                '{"task": "<what they are working on, one line>", '
                '"status": "<where it stands now: done, still running, blocked, or waiting on them; one or two lines>", '
                '"next": "<the single next step you would suggest, one line>"}')
_recaps: dict[str, tuple[str, dict]] = {}


@app.get("/recap/{agent_id}", dependencies=_PROTECTED)
async def recap(agent_id: str):
    """Task, status and a suggested next step for a user back from AFK; a side call, never sent to the session."""
    turns = cs.get_history(agent_id)
    live = cs.get_live_run(agent_id)
    running = live.prompt if live and not live.done else None
    if not turns and not running:
        raise HTTPException(status_code=404, detail="No session yet")
    key = f"{turns[-1].get('ts') if turns else ''}|{running}"
    if agent_id in _recaps and _recaps[agent_id][0] == key:
        return _recaps[agent_id][1]
    text = "\n\n".join(f"{'User' if t['role'] == 'user' else 'Claude'}: {t['content'][-1500:]}" for t in turns[-10:])
    if running:
        text += f"\n\nUser: {running}\n(Claude is still working on this.)"
    proc = await asyncio.create_subprocess_exec(
        "claude", "-p", "--model", "sonnet", "--tools", "", "--no-session-persistence", "--system-prompt", RECAP_PROMPT,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, cwd="/tmp",
    )
    out = (await proc.communicate(text.encode()))[0].decode()
    try:
        data = json.JSONDecoder().raw_decode(out[out.index("{"):])[0]
    except ValueError:
        raise HTTPException(status_code=502, detail="Recap failed")
    _recaps[agent_id] = (key, data)
    return data


@app.get("/sessions", dependencies=_PROTECTED)
async def list_sessions():
    """Past chats (from sessions.jsonl), newest first — powers the picker."""
    return {"sessions": await asyncio.to_thread(cs.list_conversations)}


class OpenSessionRequest(BaseModel):
    session_id: str
    agent_id: str = "default"


class OpenLocalSessionRequest(OpenSessionRequest):
    cwd: str = ""  # workspace-relative folder the session was created in


def _reject_if_busy(agent_id: str) -> None:
    if cs.is_busy(agent_id):
        raise HTTPException(status_code=409, detail="This agent is running a task; stop it or wait before opening another chat")


@app.post("/sessions/open", dependencies=_PROTECTED)
async def open_session(req: OpenSessionRequest):
    """Reopen a past chat in an agent tab: restore its turns and set it as the
    --resume target so the next prompt continues it."""
    _reject_if_busy(req.agent_id)
    turns = await asyncio.to_thread(cs.open_conversation, req.agent_id, req.session_id)
    if turns is None:
        raise HTTPException(status_code=404, detail="Unknown session_id")
    return {"history": turns}


@app.get("/sessions/local", dependencies=_PROTECTED)
async def list_local_sessions(cwd: str = "", limit: int = 30):
    """Claude Code's own sessions for a workspace folder (VS Code / terminal chats), newest first."""
    import local_sessions

    abs_cwd = _resolve_workspace_path(cwd, outside_status=403) if cwd else cs.SESSION_CWD
    return {"sessions": await asyncio.to_thread(local_sessions.list_local_sessions, abs_cwd, max(1, min(limit, 100)))}


@app.post("/sessions/open-local", dependencies=_PROTECTED)
async def open_local_session(req: OpenLocalSessionRequest):
    """Point an agent tab at a Claude Code session from that folder's store."""
    _reject_if_busy(req.agent_id or "default")
    abs_cwd = _resolve_workspace_path(req.cwd, outside_status=403) if req.cwd else cs.SESSION_CWD
    if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", req.session_id):
        raise HTTPException(status_code=400, detail="Invalid session_id")
    turns = await asyncio.to_thread(cs.open_local_session, req.agent_id or "default", req.session_id, abs_cwd)
    if turns is None:
        raise HTTPException(status_code=404, detail="Unknown local session")
    return {"history": turns, "cwd": abs_cwd}


_TREE_SKIP = {
    ".git", "__pycache__", "node_modules", ".venv", "venv", ".next",
    "dist", "build", ".cache", ".pytest_cache", "*.egg-info",
}


def _build_tree(abs_path: str, rel_path: str, depth: int) -> dict:
    name = os.path.basename(abs_path) or "workspace"
    node: dict = {"name": name, "path": rel_path, "type": "dir", "children": []}
    if depth == 0:
        return node
    try:
        entries = sorted(os.listdir(abs_path), key=lambda e: (not os.path.isdir(os.path.join(abs_path, e)), e.lower()))
    except OSError:
        return node
    for entry in entries:
        if entry.startswith(".") or entry in _TREE_SKIP:
            continue
        child_abs = os.path.join(abs_path, entry)
        child_rel = (rel_path + "/" + entry).lstrip("/")
        if os.path.isdir(child_abs):
            node["children"].append(_build_tree(child_abs, child_rel, depth - 1))
        elif (size := _size(child_abs)) is not None:
            node["children"].append({"name": entry, "path": child_rel, "type": "file", "size": size})
    return node


def _size(path: str) -> int | None:
    """File size, or None for a broken symlink / vanished file."""
    try:
        return os.path.getsize(path)
    except OSError:
        return None


@app.get("/tree", dependencies=_PROTECTED)
async def get_tree(depth: int = 4):
    depth = max(1, min(depth, 12))
    return await asyncio.to_thread(_build_tree, WORKSPACE_ROOT, "", depth)


def _list_dir(abs_path: str) -> dict:
    root = os.path.realpath(WORKSPACE_ROOT)
    dirs, files = [], []
    for entry in sorted(os.listdir(abs_path), key=str.lower):
        if entry.startswith('.'):
            continue
        entry_abs = os.path.join(abs_path, entry)
        rel = os.path.relpath(entry_abs, root).replace("\\", "/")
        if os.path.isdir(entry_abs):
            dirs.append({"name": entry, "path": rel})
        elif (size := _size(entry_abs)) is not None:
            files.append({"name": entry, "path": rel, "size": size})
    rel_cur = os.path.relpath(abs_path, root).replace("\\", "/")
    return {"path": "" if rel_cur == "." else rel_cur, "dirs": dirs, "files": files}


@app.get("/files", dependencies=_PROTECTED)
async def list_files(path: str = ""):
    abs_path = _resolve_workspace_path(path, outside_status=400)
    _reject_sensitive_path(abs_path)
    if not os.path.isdir(abs_path):
        raise HTTPException(status_code=404, detail="Not a directory")
    return await asyncio.to_thread(_list_dir, abs_path)


@app.post("/reset_memory", dependencies=_PROTECTED)
async def reset_memory(request: ResetMemoryRequest):
    agent_id = request.agent_id.strip()
    if not agent_id:
        raise HTTPException(status_code=400, detail="agent_id cannot be empty")
    cs.reset_session(agent_id)
    return {"agent_id": agent_id, "status": "reset"}


@app.get("/repos/unshipped", dependencies=_PROTECTED)
async def get_unshipped():
    return await repos.unshipped(WORKSPACE_ROOT)


@app.get("/repos/diffstat", dependencies=_PROTECTED)
async def get_diffstat(repo: str, head: str, base: str | None = None):
    try:
        return await asyncio.to_thread(repos.diffstat, WORKSPACE_ROOT, repo, head, base)
    except (ValueError, subprocess.CalledProcessError, OSError):
        raise HTTPException(status_code=404, detail="No such diff")


# ── Workspace path resolution + sensitive-file blocklist ─────────────────────

_BLOCKED_FILE_EXTS = {".db"}


def _resolve_workspace_path(path: str, outside_status: int = 403) -> str:
    """
    Resolve a user-supplied path and enforce workspace containment.

    Uses os.path.realpath on both sides (resolves symlinks / 8.3 names) and a
    case-insensitive commonpath comparison (Windows). Raises HTTPException with
    `outside_status` if the resolved path escapes WORKSPACE_ROOT.
    """
    if "\x00" in path:
        raise HTTPException(status_code=400, detail="Invalid path")
    candidate = path if os.path.isabs(path) else os.path.join(WORKSPACE_ROOT, path)
    abs_path = os.path.realpath(candidate)
    root = os.path.realpath(WORKSPACE_ROOT)
    try:
        inside = os.path.commonpath(
            [os.path.normcase(root), os.path.normcase(abs_path)]
        ) == os.path.normcase(root)
    except ValueError:  # e.g. different drives on Windows
        inside = False
    if not inside:
        raise HTTPException(status_code=outside_status, detail="Path outside workspace")
    return abs_path


def _reject_sensitive_path(abs_path: str) -> None:
    """403 for dotfile/dot-directory components (.env, .git, …) and .db files."""
    rel = os.path.relpath(abs_path, os.path.realpath(WORKSPACE_ROOT))
    components = rel.replace("\\", "/").split("/")
    if any(part.startswith(".") and part != "." for part in components):
        raise HTTPException(status_code=403, detail="Access to this path is forbidden")
    if os.path.splitext(abs_path)[1].lower() in _BLOCKED_FILE_EXTS:
        raise HTTPException(status_code=403, detail="Access to this file type is forbidden")


_IMAGE_MIMETYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
}


@app.get("/image", dependencies=_PROTECTED)
async def get_image(path: str):
    """Serve an image file from within the workspace."""
    abs_path = _resolve_workspace_path(path, outside_status=403)
    _reject_sensitive_path(abs_path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    ext = os.path.splitext(abs_path)[1].lower()
    if ext not in _IMAGE_MIMETYPES:
        raise HTTPException(status_code=400, detail="Not an image file")
    return FileResponse(abs_path, media_type=_IMAGE_MIMETYPES[ext])


@app.get("/serve", dependencies=_PROTECTED)
async def serve_raw(path: str):
    """Serve a workspace file with correct Content-Type (for iframe preview)."""
    abs_path = _resolve_workspace_path(path, outside_status=403)
    _reject_sensitive_path(abs_path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(abs_path)


@app.get("/analytics")
async def analytics_redirect():
    return RedirectResponse(url="/static/analytics.html")


class TelemetryEvent(BaseModel):
    session_key: str
    agent_id: str = "default"
    event_type: str
    payload: dict = {}
    ts: str | None = None


@app.post("/telemetry", dependencies=_PROTECTED)
async def post_telemetry(event: TelemetryEvent):
    await asyncio.to_thread(
        analytics.record_telemetry,
        session_key=event.session_key,
        agent_id=event.agent_id,
        event_type=event.event_type,
        payload=event.payload,
        client_ts=event.ts,
    )
    return {"ok": True}


@app.get("/analytics/summary", dependencies=_PROTECTED)
async def analytics_summary():
    return await asyncio.to_thread(analytics.query_summary)


@app.get("/analytics/habits", dependencies=_PROTECTED)
async def analytics_habits(days: int = 14):
    return await asyncio.to_thread(analytics.query_habits, days)


@app.get("/analytics/sessions", dependencies=_PROTECTED)
async def analytics_sessions(limit: int = 50, offset: int = 0):
    return {"sessions": await asyncio.to_thread(analytics.query_sessions, limit=limit, offset=offset)}


@app.get("/analytics/tools", dependencies=_PROTECTED)
async def analytics_tools(limit: int = 30):
    return {"tools": await asyncio.to_thread(analytics.query_tools, limit=limit)}


@app.get("/analytics/perf", dependencies=_PROTECTED)
async def analytics_perf():
    return await asyncio.to_thread(analytics.query_perf)


@app.get("/analytics/cost", dependencies=_PROTECTED)
async def analytics_cost(days: int = 30):
    return {"days": days, "data": await asyncio.to_thread(analytics.query_cost, days=days)}


@app.get("/analytics/telemetry/summary", dependencies=_PROTECTED)
async def analytics_telemetry_summary():
    return {"events": await asyncio.to_thread(analytics.query_telemetry_summary)}


@app.get("/analytics/rate_limits", dependencies=_PROTECTED)
async def analytics_rate_limits(limit: int = 20):
    return {"events": await asyncio.to_thread(analytics.query_rate_limit_events, limit=limit)}


@app.get("/file", dependencies=_PROTECTED)
async def get_file(path: str):
    abs_path = _resolve_workspace_path(path, outside_status=400)
    _reject_sensitive_path(abs_path)
    if not os.path.exists(abs_path) or not os.path.isfile(abs_path):
        return {"content": None, "exists": False}
    content = await _read_file(abs_path)
    return {"content": content, "exists": True}


class ShellInput(BaseModel):
    data: str


class ShellSize(BaseModel):
    cols: int = Field(ge=2, le=1000)
    rows: int = Field(ge=2, le=1000)


# The id names the shell's log file.
ShellId = Annotated[str, Path(pattern=r"^[\w-]{1,64}$")]


def _running_shell(shell_id: str) -> shells.Shell:
    shell = shells.get(shell_id)
    if shell is None:
        raise HTTPException(status_code=404, detail="No such shell")
    return shell


@app.get("/shell/{shell_id}/stream", dependencies=_PROTECTED)
async def shell_stream(shell_id: ShellId, cwd: str = "", cols: int = 80, rows: int = 24):
    """Attach to a shell, starting it if needed: base64 output as SSE, scrollback first, an `exit` event last."""
    abs_cwd = _resolve_workspace_path(cwd, outside_status=403) if cwd else cs.SESSION_CWD
    if not os.path.isdir(abs_cwd):
        raise HTTPException(status_code=404, detail="cwd is not a directory")
    size = ShellSize(cols=cols, rows=rows)
    shell = shells.open(shell_id, abs_cwd, size.cols, size.rows)

    async def follow():
        pos = None
        while True:
            changed = shell.changed
            data, pos = shell.since(pos)
            if data:
                yield f"data: {base64.b64encode(data).decode()}\n\n"
            if shell.exited:
                yield "event: exit\ndata: {}\n\n"
                return
            try:
                await asyncio.wait_for(changed.wait(), timeout=KEEPALIVE_SECONDS)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"

    return StreamingResponse(follow(), media_type="text/event-stream")


@app.post("/shell/{shell_id}/input", dependencies=_PROTECTED)
async def shell_input(shell_id: ShellId, body: ShellInput):
    await _running_shell(shell_id).write(body.data.encode())
    return {"ok": True}


@app.post("/shell/{shell_id}/resize", dependencies=_PROTECTED)
async def shell_resize(shell_id: ShellId, size: ShellSize):
    await _running_shell(shell_id).resize(size.cols, size.rows)
    return {"ok": True}


@app.delete("/shell/{shell_id}", dependencies=_PROTECTED)
async def shell_close(shell_id: ShellId):
    shells.close(shell_id)
    return {"ok": True}
