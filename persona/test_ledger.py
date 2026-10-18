"""Ledger commits only the given paths, and revert undoes exactly that change."""
import subprocess

import ledger


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def test_commit_then_revert(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, "LEDGER", str(tmp_path / "ledger.jsonl"))
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "t@t")
    git(repo, "config", "user.name", "t")
    (repo / "profile.md").write_text("v1\n")
    (repo / "other.txt").write_text("someone else's work\n")
    git(repo, "add", "other.txt")
    git(repo, "commit", "-qm", "base", "--", "other.txt")
    (repo / "other.txt").write_text("uncommitted edit from another session\n")

    cid = ledger.commit(str(repo), ["profile.md"], "persona v1", metrics={"win": .7})
    assert "other.txt" not in git(repo, "show", "--name-only", "HEAD")
    assert ledger.changes()[0]["id"] == cid

    ledger.revert(cid, by="test")
    assert not (repo / "profile.md").exists()
    assert (repo / "other.txt").read_text() == "uncommitted edit from another session\n"
    assert ledger.changes()[0]["reverted_by"]["by"] == "test"


def test_revert_runs_undo(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, "LEDGER", str(tmp_path / "ledger.jsonl"))
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "t@t")
    git(repo, "config", "user.name", "t")
    (repo / "job.sh").write_text("echo hi\n")
    side_effect = tmp_path / "installed"
    side_effect.write_text("x")
    cid = ledger.commit(str(repo), ["job.sh"], "install job", undo=f"rm {side_effect}")
    ledger.revert(cid)
    assert not side_effect.exists()
