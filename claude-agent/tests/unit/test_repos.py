import json
import subprocess

import pytest

import repos


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def commit(path, name, text="x"):
    (path / name).write_text(text)
    git(path, "add", name)
    git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", f"add {name}")


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """clean (pushed), dirty (edited, staged, untracked), ahead (2 unpushed), local (a branch with no upstream)."""
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    root = tmp_path / "code"
    root.mkdir()
    for name in ("clean", "dirty", "ahead", "local"):
        repo = root / name
        git(root, "clone", "-q", str(remote), name)
        git(repo, "checkout", "-qb", f"{name}-main")
        commit(repo, "a.txt", name)
        git(repo, "push", "-qu", "origin", f"{name}-main")
    commit(root / "dirty", "staged.txt")
    git(root / "dirty", "reset", "-q", "--soft", "HEAD~1")
    git(root / "dirty", "push", "-qf", "origin", "dirty-main")
    (root / "dirty" / "a.txt").write_text("changed")
    (root / "dirty" / "new.txt").write_text("new")
    commit(root / "ahead", "b.txt")
    commit(root / "ahead", "c.txt")
    git(root / "local", "checkout", "-qb", "feature")
    commit(root / "local", "f.txt")
    (root / "not-a-repo").mkdir()
    monkeypatch.setattr(repos, "PROJECTS", str(tmp_path / "claude"))
    return root


def transcript(tmp_path, sid, title, *tools):
    d = tmp_path / "claude" / "proj"
    d.mkdir(parents=True, exist_ok=True)
    rows = [{"type": "ai-title", "aiTitle": title}]
    for i, (name, args) in enumerate(tools):
        rows.append({"timestamp": f"2026-12-29T0{i}:00:00Z", "message": {"content": [{"type": "tool_use", "name": name, "input": args}]}})
    (d / f"{sid}.jsonl").write_text("\n".join(json.dumps(r) for r in rows))


async def test_buckets(ws):
    got = await repos.unshipped(str(ws))
    by = {r["name"]: r for r in got["repos"]}
    assert set(by) == {"clean", "dirty", "ahead", "local"}
    assert by["clean"]["clean"] and got["repos"][-1]["name"] == "clean"
    assert {(f["path"], f["state"]) for f in by["dirty"]["files"]} == {("a.txt", "modified"), ("staged.txt", "staged"), ("new.txt", "untracked")}
    [ahead] = by["ahead"]["branches"]
    assert (ahead["ahead"], ahead["upstream"], [c["subject"] for c in ahead["commits"]]) == (2, "origin/ahead-main", ["add c.txt", "add b.txt"])
    [feature] = by["local"]["branches"]
    assert (feature["branch"], feature["upstream"], feature["ahead"]) == ("feature", None, 1)
    assert (got["dirty_repos"], got["files"], got["commits"]) == (3, 3, 3)


async def test_gone_upstream_counts_as_local(ws):
    git(ws / "ahead", "push", "-q", "origin", "--delete", "ahead-main")
    git(ws / "ahead", "fetch", "-q", "--prune")
    [b] = [r for r in (await repos.unshipped(str(ws)))["repos"] if r["name"] == "ahead"][0]["branches"]
    assert (b["upstream"], b["ahead"]) == (None, 3)


async def test_broken_repo_reports_error(ws):
    (ws / "broken").mkdir()
    (ws / "broken" / ".git").write_text("gitdir: /nowhere")
    broken = [r for r in (await repos.unshipped(str(ws)))["repos"] if r["name"] == "broken"][0]
    assert broken["error"]


async def test_files_grouped_by_session_that_edited_them(ws, tmp_path):
    transcript(tmp_path, "aaaa1111-x", "Fix the dirty thing", ("Edit", {"file_path": str(ws / "dirty" / "a.txt")}))
    transcript(tmp_path, "bbbb2222-x", "Other task", ("Bash", {"command": "echo hi > code/dirty/new.txt"}), ("Bash", {"command": "cat code/dirty/staged.txt"}))
    dirty = [r for r in (await repos.unshipped(str(ws)))["repos"] if r["name"] == "dirty"][0]
    task = {f["path"]: f["task"] for f in dirty["files"]}
    assert task == {"a.txt": "aaaa1111-x", "new.txt": "bbbb2222-x", "staged.txt": None}
    assert dirty["tasks"]["aaaa1111-x"]["title"] == "Fix the dirty thing"


def test_diffstat_counts_lines_from_the_merge_base_and_rejects_odd_refs(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    commit(repo, "a.txt", "1\n2\n")
    git(repo, "checkout", "-qb", "feature")
    commit(repo, "b.txt", "1\n2\n3\n")
    assert repos.diffstat(str(tmp_path), "r", "feature") == {
        "files": [{"path": "b.txt", "added": 3, "removed": 0}], "added": 3, "removed": 0}
    for bad in ("--output=x", "a..b"):
        with pytest.raises(ValueError):
            repos.diffstat(str(tmp_path), "r", bad)
