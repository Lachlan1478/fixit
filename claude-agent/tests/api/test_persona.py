"""Persona ledger endpoints: list changes and calls, revert a change, refuse a double revert."""
import subprocess

import pytest

import persona_routes
import server  # noqa: F401  load_dotenv runs at import; doing it here lets conftest strip AGENT_API_KEY afterwards


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


@pytest.fixture
def change(tmp_path, monkeypatch):
    ledger = persona_routes.ledger
    monkeypatch.setattr(ledger, "LEDGER", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setattr(ledger, "CALLS", str(tmp_path / "calls.jsonl"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "profile.md").write_text("v1\n")
    ledger.log_call("sonnet", "sys", "prompt", "out", "test")
    return repo, ledger.commit(str(repo), ["profile.md"], "persona v1")


@pytest.mark.api
async def test_lists_changes_and_calls(client, change):
    _, cid = change
    changes = (await client.get("/persona/changes")).json()
    assert changes[0]["id"] == cid and changes[0]["reverted_by"] is None
    assert (await client.get("/persona/calls")).json()[0]["caller"] == "test"


@pytest.mark.api
async def test_revert_then_refuse_second(client, change):
    repo, cid = change
    assert (await client.post(f"/persona/revert/{cid}")).status_code == 200
    assert not (repo / "profile.md").exists()
    assert (await client.get("/persona/changes")).json()[0]["reverted_by"]["by"] == "dashboard"
    assert (await client.post(f"/persona/revert/{cid}")).status_code == 409


@pytest.mark.api
async def test_revert_unknown(client, change):
    assert (await client.post("/persona/revert/nope")).status_code == 404


@pytest.mark.api
async def test_shadow_rows_and_summary(client, tmp_path, monkeypatch):
    import json
    import shadow as sh
    path = tmp_path / "shadow.jsonl"
    rows = [{"id": "a", "real": "fix all", "persona": "fix all", "real_intent": "approve", "persona_intent": "approve", "control": False, "sensible": 5},
            {"id": "b", "real": "continue", "persona": "do it", "real_intent": "continue", "persona_intent": "approve", "control": True, "sensible": None}]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    monkeypatch.setattr(sh, "SHADOW", str(path))
    body = (await client.get("/persona/shadow")).json()
    assert body["rows"][0]["id"] == "b"
    assert body["summary"]["all"] == {"n": 1, "intent_match": 1.0, "sensible_1_5": 5.0, "sensible_4_plus": 1.0}
