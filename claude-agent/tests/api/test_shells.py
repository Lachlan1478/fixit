import asyncio
import base64

import pytest

import shells


@pytest.fixture(autouse=True)
def sh(monkeypatch, tmp_path):
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setattr(shells, "LOG_DIR", str(tmp_path / "shell-logs"))
    yield
    for shell_id in list(shells._shells):
        shells.close(shell_id)


def output(body: str) -> bytes:
    return b"".join(base64.b64decode(line[6:]) for line in body.splitlines() if line.startswith("data: ") and line != "data: {}")


@pytest.mark.api
async def test_stream_starts_a_shell_and_ends_when_it_exits(client):
    stream = asyncio.create_task(client.get("/shell/t1/stream?cols=90&rows=20"))
    async with asyncio.timeout(10):
        while shells.get("t1") is None:
            await asyncio.sleep(0.01)
    assert (await client.post("/shell/t1/resize", json={"cols": 100, "rows": 30})).status_code == 200
    assert (await client.post("/shell/t1/input", json={"data": "stty size; echo api-$((1+1)); exit\n"})).status_code == 200
    body = (await asyncio.wait_for(stream, 10)).text
    assert b"api-2" in output(body) and b"30 100" in output(body)
    assert body.rstrip().endswith("event: exit\ndata: {}")


@pytest.mark.api
async def test_stream_replays_scrollback_to_a_late_client(client):
    shell = shells.open("t2", ".", 80, 24)
    await shell.write(b"echo late-$((2+2))\n")
    async with asyncio.timeout(10):
        while b"late-4" not in shell.since(None)[0]:
            await shell.changed.wait()
    stream = asyncio.create_task(client.get("/shell/t2/stream"))
    await client.post("/shell/t2/input", json={"data": "exit\n"})
    assert b"late-4" in output((await asyncio.wait_for(stream, 10)).text)


@pytest.mark.api
async def test_unknown_shell_and_outside_cwd_are_refused(client):
    assert (await client.post("/shell/nope/input", json={"data": "x"})).status_code == 404
    assert (await client.post("/shell/nope/resize", json={"cols": 80, "rows": 24})).status_code == 404
    assert (await client.get("/shell/t3/stream?cwd=../..")).status_code == 403
    assert shells.get("t3") is None
    assert (await client.get("/shell/..%5Cx/stream")).status_code == 422


@pytest.mark.api
async def test_delete_hangs_up(client):
    shells.open("t4", ".", 80, 24)
    assert (await client.delete("/shell/t4")).json() == {"ok": True}
    assert shells.get("t4") is None
