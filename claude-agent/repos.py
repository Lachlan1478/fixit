"""What under the workspace is not yet on a remote: uncommitted files, unpushed commits, stashes. Read-only."""
import asyncio
import os
import subprocess

TIMEOUT = 5
MAX_COMMITS = 20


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


def repo_status(path):
    name = os.path.basename(path)
    try:
        current = _git(path, "branch", "--show-current").strip() or None
        files = _files(path)
        branches = _branches(path)
        stashes = len(_git(path, "stash", "list").splitlines())
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        return {"name": name, "path": path, "error": str(exc)[:300]}
    unpushed = sum(b["ahead"] for b in branches)
    times = [c["ts"] for b in branches for c in b["commits"]] + [f["mtime"] for f in files if f["mtime"]]
    return {"name": name, "path": path, "branch": current, "files": files, "branches": branches, "stashes": stashes,
            "unpushed": unpushed, "oldest": min(times) if times else None,
            "clean": not files and not unpushed and not stashes}


async def unshipped(root):
    repos = await asyncio.gather(*(asyncio.to_thread(repo_status, p) for p in find_repos(root)))
    repos = sorted(repos, key=lambda r: (r.get("clean", False), r.get("oldest") or float("inf")))
    dirty = [r for r in repos if not r.get("clean", False)]
    return {"repos": repos, "dirty_repos": len(dirty),
            "files": sum(len(r.get("files", [])) for r in repos), "commits": sum(r.get("unpushed", 0) for r in repos)}
