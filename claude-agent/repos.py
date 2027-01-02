"""What under the workspace is not yet on a remote: uncommitted files, unpushed commits, stashes. Read-only."""
import asyncio
import glob
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime

TIMEOUT = 5
MAX_COMMITS = 20
PROJECTS = os.path.expanduser("~/.claude/projects")
SESSION_DAYS = 30
_EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
_WRITES = re.compile(r">|sed -i|\btee\b|\bmv\b|\bcp\b|write_text|open\(")
_PATHS = re.compile(r"[\w@.+-]+(?:/[\w@.+-]+)+")
_cache, _lock = {}, threading.Lock()


def _read_session(path):
    """(title, {path: last touched}) for one Claude transcript; shell commands count only when they look like writes."""
    title, touched = None, {}
    with open(path, errors="replace") as fh:
        for line in fh:
            if '"tool_use"' not in line and '"ai-title"' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("type") == "ai-title":
                title = rec.get("aiTitle") or title
                continue
            content = (rec.get("message") or {}).get("content")
            when = datetime.fromisoformat(rec["timestamp"].replace("Z", "+00:00")).timestamp() if rec.get("timestamp") else 0
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                args = block.get("input") or {}
                if block.get("name") in _EDIT_TOOLS:
                    paths = [args.get("file_path") or args.get("notebook_path") or ""]
                elif block.get("name") == "Bash" and _WRITES.search(args.get("command") or ""):
                    paths = [re.sub(r"^(?:\.{1,2}/)+", "", m) for m in _PATHS.findall(args["command"])]
                else:
                    continue
                for key in (p.lstrip("/") for p in paths if p):
                    touched[key] = max(touched.get(key, 0), when)
    return title, touched


def _owners():
    """Path -> (time, session id, title) of the latest recent Claude session that edited it; transcripts are re-read only when they change."""
    cutoff, owners = time.time() - SESSION_DAYS * 86400, {}
    with _lock:
        live = {}
        for path in glob.glob(f"{PROJECTS}/*/*.jsonl"):
            try:
                st = os.stat(path)
                if st.st_mtime < cutoff:
                    continue
                sig = (st.st_mtime, st.st_size)
                live[path] = _cache[path] if path in _cache and _cache[path][0] == sig else (sig, *_read_session(path))
            except OSError:
                continue
        _cache.clear()
        _cache.update(live)
    for path, (_, title, touched) in live.items():
        for key, when in touched.items():
            if title and when > owners.get(key, (0,))[0]:
                owners[key] = (when, os.path.basename(path)[:-6], title)
    return owners


def _tag(path, files, owners):
    """Set file["task"] to a session id and return {id: {title, ts}}; a shell command names a path in full or relative to a folder above it."""
    tasks = {}
    for f in files:
        parts = os.path.join(path, f["path"]).strip("/").split("/")
        hits = [owners[k] for k in ("/".join(parts[i:]) for i in range(len(parts) - 1)) if k in owners]
        if not hits:
            f["task"] = None
            continue
        when, sid, title = max(hits)
        f["task"] = sid
        tasks[sid] = {"title": title, "ts": max(when, tasks.get(sid, {}).get("ts", 0))}
    return tasks


def _git(path, *args):
    return subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, timeout=TIMEOUT, check=True).stdout


def find_repos(root):
    """`root` itself if it is a repo, then every repo one level below it."""
    found = [root] if os.path.exists(os.path.join(root, ".git")) else []
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if not name.startswith(".") and os.path.exists(os.path.join(path, ".git")):
            found.append(path)
    return found


def _files(path):
    """Changed files from porcelain v2 -z; renamed entries carry the old path as an extra NUL field."""
    out, entries = [], iter(_git(path, "status", "--porcelain=v2", "-z").split("\0"))
    for entry in entries:
        if not entry:
            continue
        kind = entry[0]
        if kind == "?":
            out.append({"path": entry[2:], "state": "untracked"})
        elif kind in "12u":
            fields = entry.split(" ", {"1": 8, "2": 9, "u": 10}[kind])
            xy = fields[1]
            state = "conflict" if kind == "u" else "staged" if xy[1] == "." else "modified"
            out.append({"path": fields[-1], "state": state})
            if kind == "2":
                next(entries, None)
    for f in out:
        try:
            f["mtime"] = int(os.lstat(os.path.join(path, f["path"])).st_mtime)
        except OSError:
            f["mtime"] = None
    return out


def _commits(path, *range_args):
    log = _git(path, "log", f"-{MAX_COMMITS}", "--format=%h%x00%ct%x00%s", *range_args)
    return [{"sha": s, "ts": int(t), "subject": subj} for s, t, subj in (l.split("\0", 2) for l in log.splitlines())]


def _branches(path):
    """Local branches holding commits that no remote has: ahead of their upstream, or with no upstream at all."""
    worktrees = {}
    for block in _git(path, "worktree", "list", "--porcelain").split("\n\n"):
        lines = dict(l.split(" ", 1) for l in block.splitlines() if " " in l)
        if "branch" in lines:
            worktrees[lines["branch"].removeprefix("refs/heads/")] = lines["worktree"]
    out = []
    refs = _git(path, "for-each-ref", "refs/heads", "--format=%(refname:short)%00%(upstream:short)%00%(upstream:track)")
    for line in refs.splitlines():
        branch, upstream, track = line.split("\0")
        if track == "[gone]":
            upstream = ""
        if upstream:
            behind, ahead = map(int, _git(path, "rev-list", "--left-right", "--count", f"{upstream}...{branch}").split())
            pending = f"{upstream}..{branch}"
        else:
            behind, pending = 0, None
            ahead = int(_git(path, "rev-list", "--count", branch, "--not", "--remotes"))
        if ahead:
            commits = _commits(path, pending) if pending else _commits(path, branch, "--not", "--remotes")
        else:
            commits = []
        if ahead or behind:
            out.append({"branch": branch, "upstream": upstream or None, "ahead": ahead, "behind": behind,
                        "worktree": worktrees.get(branch), "commits": commits})
    return out


def repo_status(path, owners=None):
    name = os.path.basename(path)
    try:
        current = _git(path, "branch", "--show-current").strip() or None
        files = _files(path)
        branches = _branches(path)
        stashes = len(_git(path, "stash", "list").splitlines())
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        return {"name": name, "path": path, "error": str(exc)[:300]}
    tasks = _tag(path, files, owners or {})
    unpushed = sum(b["ahead"] for b in branches)
    times = [c["ts"] for b in branches for c in b["commits"]] + [f["mtime"] for f in files if f["mtime"]]
    return {"name": name, "path": path, "branch": current, "files": files, "tasks": tasks, "branches": branches, "stashes": stashes,
            "unpushed": unpushed, "oldest": min(times) if times else None,
            "clean": not files and not unpushed and not stashes}


async def unshipped(root):
    owners = await asyncio.to_thread(_owners)
    repos = await asyncio.gather(*(asyncio.to_thread(repo_status, p, owners) for p in find_repos(root)))
    repos = sorted(repos, key=lambda r: (r.get("clean", False), r.get("oldest") or float("inf")))
    dirty = [r for r in repos if not r.get("clean", False)]
    return {"repos": repos, "dirty_repos": len(dirty),
            "files": sum(len(r.get("files", [])) for r in repos), "commits": sum(r.get("unpushed", 0) for r in repos)}


_REF = re.compile(r"^[\w][\w./-]*$")


def diffstat(root, repo, head, base=None):
    """Files changed and lines added/removed from the merge base of `base` (default main) to `head`."""
    base = base or "main"
    if not all(_REF.match(x) for x in (repo, head, base)) or ".." in repo + head + base:
        raise ValueError("bad ref")
    out = _git(os.path.join(root, repo), "diff", "--numstat", f"{base}...{head}")
    files = []
    for line in out.splitlines():
        a, r, path = line.split("\t", 2)
        files.append({"path": path, "added": int(a) if a.isdigit() else 0, "removed": int(r) if r.isdigit() else 0})
    return {"files": files, "added": sum(f["added"] for f in files), "removed": sum(f["removed"] for f in files)}
