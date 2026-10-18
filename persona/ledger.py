"""Append-only logs of the persona project: every model call, every change (a git commit) and every revert."""
import json, os, subprocess
from datetime import datetime, timezone

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
CALLS = os.path.join(DATA, "calls.jsonl")
LEDGER = os.path.join(DATA, "ledger.jsonl")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _append(path, entry):
    os.makedirs(DATA, exist_ok=True)
    with open(path, "a") as fh:
        fh.write(json.dumps({"ts": _now(), **entry}, ensure_ascii=False) + "\n")


def _read(path):
    return [json.loads(l) for l in open(path)] if os.path.exists(path) else []


def log_call(model, system, prompt, output, caller):
    _append(CALLS, {"model": model, "caller": caller, "system": system, "prompt": prompt, "output": output})


def calls(limit=50):
    return _read(CALLS)[-limit:][::-1]


def _git(repo, *args):
    run = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if run.returncode:
        raise RuntimeError(run.stderr.strip() or run.stdout.strip())
    return run.stdout.strip()


def commit(repo, paths, title, detail="", metrics=None, undo=None):
    """Commit only `paths` in `repo` (other sessions' work stays untouched) and record it as a revertable change.

    `undo` is a shell command that reverses side effects outside git (e.g. unloading a LaunchAgent); revert runs it.
    """
    _git(repo, "add", "--", *paths)
    _git(repo, "commit", "-m", f"{title}\n\n{detail}".strip(), "--only", "--", *paths)
    sha = _git(repo, "rev-parse", "HEAD")
    _append(LEDGER, {"kind": "change", "id": sha[:10], "repo": repo, "commit": sha, "title": title, "detail": detail, "metrics": metrics or {}, "undo": undo})
    return sha[:10]


def record_eval(change_id, dirty, run, report):
    """Attach an evaluation's headline numbers to a change; dirty means it ran on uncommitted edits on top of it."""
    _append(LEDGER, {"kind": "eval", "id": change_id, "dirty": dirty, "run": run, "calibration": report.get("calibration"), "split": report["split"], "n": report["n"],
                     "modes": report["modes"], "persona_vs_generic": report.get("persona_vs_generic")})


def revert(change_id, by="dashboard"):
    """`git revert` a recorded change and log it; raises with git's message if it cannot apply cleanly."""
    change = next(e for e in changes() if e["id"] == change_id)
    if change.get("reverted_by"):
        raise RuntimeError(f"{change_id} is already reverted")
    if change.get("undo"):
        subprocess.run(change["undo"], shell=True, capture_output=True, text=True)
    _git(change["repo"], "revert", "--no-edit", change["commit"])
    sha = _git(change["repo"], "rev-parse", "HEAD")[:10]
    _append(LEDGER, {"kind": "revert", "id": sha, "reverts": change_id, "repo": change["repo"], "by": by, "title": f"Revert: {change['title']}"})
    return sha


def changes():
    """Changes newest first, each with its evals and whether it has been reverted."""
    entries = _read(LEDGER)
    reverted = {e["reverts"]: e for e in entries if e["kind"] == "revert"}
    out = []
    for e in entries:
        if e["kind"] == "change":
            out.append({**e, "evals": [x for x in entries if x["kind"] == "eval" and x["id"] == e["id"]],
                        "reverted_by": reverted.get(e["id"])})
    return out[::-1]
