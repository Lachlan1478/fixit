import asyncio
import os

import pytest

import shells


@pytest.fixture(autouse=True)
def sh(monkeypatch, tmp_path):
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setattr(shells, "LOG_DIR", str(tmp_path / "shell-logs"))
    yield
    for shell_id in list(shells._shells):
        shells.close(shell_id)


async def until(shell, done, timeout=10):
    async with asyncio.timeout(timeout):
        while True:
            changed = shell.changed
            data, _ = shell.since(None)
            if done(data):
                return data
            await changed.wait()


@pytest.mark.unit
async def test_runs_commands_in_its_folder(tmp_path):
    shell = shells.open("a", str(tmp_path), 80, 24)
    await shell.write(b"echo sum-$((40+2)); pwd\n")
    await until(shell, lambda d: b"sum-42" in d and os.path.realpath(tmp_path).encode() in d)


@pytest.mark.unit
async def test_resize_reaches_the_terminal(tmp_path):
    shell = shells.open("a", str(tmp_path), 80, 24)
    await shell.resize(100, 30)
    await shell.write(b"stty size\n")
    await until(shell, lambda d: b"30 100" in d)


@pytest.mark.unit
async def test_resizing_to_the_same_size_still_signals_the_app(tmp_path):
    shell = shells.open("a", str(tmp_path), 80, 24)
    await shell.write(b"trap 'echo winch-$((1+1))' WINCH; echo ready-$((2+2)); while :; do sleep 0.05; done\n")
    await until(shell, lambda d: b"ready-4" in d)
    await shell.resize(80, 24)
    await until(shell, lambda d: b"winch-2" in d)
    await shell.write(b"\x03stty size\n")
    await until(shell, lambda d: b"24 80" in d)


@pytest.mark.unit
async def test_open_reuses_a_running_shell_and_replaces_an_exited_one(tmp_path):
    shell = shells.open("a", str(tmp_path), 80, 24)
    assert shells.open("a", str(tmp_path), 80, 24) is shell
    await shell.write(b"exit\n")
    await until(shell, lambda d: shell.exited)
    assert shells.open("a", str(tmp_path), 80, 24) is not shell


@pytest.mark.unit
async def test_scrollback_is_capped_and_offsets_survive_the_trim(tmp_path, monkeypatch):
    monkeypatch.setattr(shells, "SCROLLBACK", 2000)
    shell = shells.open("a", str(tmp_path), 80, 24)
    await shell.write(b"seq 1 2000; echo fin-$((1+1))\n")
    await until(shell, lambda d: b"fin-2" in d)
    data, end = shell.since(0)
    assert len(shell.buf) <= 2000 and end > 2000
    assert shell.since(end) == (b"", end)


@pytest.mark.unit
async def test_a_replay_restores_modes_set_by_trimmed_output(tmp_path, monkeypatch):
    monkeypatch.setattr(shells, "SCROLLBACK", 2000)
    shell = shells.open("a", str(tmp_path), 80, 24)
    await shell.write(b"printf '\\033[?1049h\\033[?1000;1006h\\033[?1006l'; seq 1 2000; echo fin-$((1+1))\n")
    await until(shell, lambda d: b"fin-2" in d)
    data, end = shell.since(None)
    assert b"\x1b[?1049h\x1b[?1000h\x1b[?1006l\n" in data[:40]
    assert shell.since(end - 5)[0] == bytes(shell.buf[-5:])


@pytest.mark.unit
async def test_close_hangs_up(tmp_path):
    shell = shells.open("a", str(tmp_path), 80, 24)
    shells.close("a")
    assert shells.get("a") is None
    await until(shell, lambda d: shell.exited)


@pytest.mark.unit
async def test_output_is_logged_and_a_later_shell_starts_from_it(tmp_path):
    shell = shells.open("a", str(tmp_path), 80, 24)
    await shell.write(b"echo kept-$((3+4)); exit\n")
    await until(shell, lambda d: shell.exited)
    with open(tmp_path / "shell-logs" / "a.log", "rb") as f:
        logged = f.read()
    assert b"kept-7" in logged and f"in {tmp_path}]".encode() in logged
    del shells._shells["a"]  # as after a server restart
    again = shells.open("a", str(tmp_path), 80, 24)
    data, end = again.since(None)
    assert b"kept-7" in data and data.count(b"[shell started ") == 2
    assert again.since(end) == (b"", end)
