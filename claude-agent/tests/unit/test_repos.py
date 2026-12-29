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
def ws(tmp_path):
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
    return root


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
