"""
Unit tests for claude_session.py — pure Python, no subprocess, no server.

Tests cover:
- _summarise_tool(): human-readable summaries for all tool types
- get_history(): per-agent conversation history
- reset_session(): clearing history + session_id
"""

import pytest

import claude_session as cs
from claude_session import _summarise_tool, get_history, reset_session


# ── _summarise_tool tests ─────────────────────────────────────────────────────

@pytest.mark.unit
def test_summarise_write():
    result = _summarise_tool("Write", {"file_path": "foo.py"})
    assert result == "Writing foo.py"


@pytest.mark.unit
def test_summarise_edit():
    result = _summarise_tool("Edit", {"file_path": "bar.ts"})
    assert result == "Editing bar.ts"


@pytest.mark.unit
def test_summarise_multiedit():
    result = _summarise_tool("MultiEdit", {"file_path": "baz.js"})
    assert result == "Editing baz.js"


@pytest.mark.unit
def test_summarise_read():
    result = _summarise_tool("Read", {"file_path": "README.md"})
    assert result == "Reading README.md"


@pytest.mark.unit
def test_summarise_bash():
    result = _summarise_tool("Bash", {"command": "npm install"})
    assert result == "Running: npm install"


@pytest.mark.unit
def test_summarise_bash_truncates():
    long_cmd = "x" * 200
    result = _summarise_tool("Bash", {"command": long_cmd})
    assert result == "Running: " + "x" * 80


@pytest.mark.unit
def test_summarise_glob():
    result = _summarise_tool("Glob", {"pattern": "**/*.ts"})
    assert result == "Searching: **/*.ts"


@pytest.mark.unit
def test_summarise_grep():
    result = _summarise_tool("Grep", {"pattern": "TODO"})
    assert result == "Searching: TODO"


@pytest.mark.unit
def test_summarise_webfetch():
    result = _summarise_tool("WebFetch", {"url": "https://example.com/docs"})
    assert result == "Fetching: https://example.com/docs"


@pytest.mark.unit
def test_summarise_websearch():
    result = _summarise_tool("WebSearch", {"query": "pytest asyncio fixtures"})
    assert result == "Searching web: pytest asyncio fixtures"


@pytest.mark.unit
def test_summarise_ls():
    result = _summarise_tool("LS", {"path": "/tmp"})
    assert result == "Listing"


@pytest.mark.unit
def test_summarise_unknown():
    result = _summarise_tool("MyCustomTool", {"foo": "bar"})
    assert result == "MyCustomTool"


# ── get_history tests ─────────────────────────────────────────────────────────

@pytest.mark.unit
def test_get_history_empty():
    result = get_history("fresh-agent-xyz")
    assert result == []


@pytest.mark.unit
def test_get_history_returns_turns():
    turns = [
        {"role": "user", "content": "hello", "ts": "2024-01-01T00:00:00+00:00"},
        {"role": "assistant", "content": "hi", "ts": "2024-01-01T00:00:01+00:00", "model": "sonnet"},
    ]
    cs._conversation_history["test-agent-abc"] = turns
    result = get_history("test-agent-abc")
    assert result == turns


# ── reset_session tests ───────────────────────────────────────────────────────

@pytest.mark.unit
def test_reset_clears_history():
    cs._conversation_history["my-agent"] = [
        {"role": "user", "content": "do something", "ts": "2024-01-01T00:00:00+00:00"},
    ]
    cs._agent_sessions["my-agent"] = "sess-abc123"

    reset_session("my-agent")

    assert get_history("my-agent") == []
    assert "my-agent" not in cs._agent_sessions


@pytest.mark.unit
def test_reset_unknown_agent():
    # Should silently succeed even if the agent never existed
    reset_session("nonexistent-agent-id-never-used")


@pytest.mark.unit
def test_reset_only_affects_target_agent():
    cs._conversation_history["agent-a"] = [{"role": "user", "content": "a"}]
    cs._conversation_history["agent-b"] = [{"role": "user", "content": "b"}]

    reset_session("agent-a")

    assert get_history("agent-a") == []
    assert get_history("agent-b") == [{"role": "user", "content": "b"}]


# ── _get_agent_lock tests ─────────────────────────────────────────────────────

@pytest.mark.unit
def test_agent_lock_is_stable_per_agent():
    lock_a = cs._get_agent_lock("agent-a")
    assert cs._get_agent_lock("agent-a") is lock_a


@pytest.mark.unit
def test_agent_lock_differs_between_agents():
    assert cs._get_agent_lock("agent-a") is not cs._get_agent_lock("agent-b")


# ── _idle_timeout_s tests ─────────────────────────────────────────────────────

@pytest.mark.unit
def test_idle_timeout_default(monkeypatch):
    monkeypatch.delenv("CLAUDE_IDLE_TIMEOUT_S", raising=False)
    assert cs._idle_timeout_s() == cs._DEFAULT_IDLE_TIMEOUT_S


@pytest.mark.unit
def test_idle_timeout_from_env(monkeypatch):
    monkeypatch.setenv("CLAUDE_IDLE_TIMEOUT_S", "42.5")
    assert cs._idle_timeout_s() == 42.5


@pytest.mark.unit
def test_idle_timeout_invalid_falls_back(monkeypatch):
    monkeypatch.setenv("CLAUDE_IDLE_TIMEOUT_S", "not-a-number")
    assert cs._idle_timeout_s() == cs._DEFAULT_IDLE_TIMEOUT_S


# ── system prompt tests ───────────────────────────────────────────────────────

@pytest.mark.unit
def test_system_prompt_pins_absolute_workspace_root():
    """The system prompt must state the absolute workspace root so Claude does
    not guess a similarly-named sibling directory (regression: files were
    written to ...\claude-phone instead of ...\claude_phone)."""
    assert cs.WORKSPACE_ROOT in cs._SYSTEM_PROMPT
    # No unrendered f-string placeholders left behind.
    assert "{" not in cs._SYSTEM_PROMPT and "}" not in cs._SYSTEM_PROMPT


def test_dashboard_prompt_describes_the_projects_tab():
    import os
    import re

    prompt = cs._system_prompt("/w/lifetracker", "dashboard")
    assert "Projects tab" in prompt and "mobile-first" not in prompt
    assert "/w/lifetracker" in prompt and cs.WORKSPACE_ROOT in prompt
    assert os.path.join(os.path.dirname(os.path.abspath(cs.__file__)), "screenshot.py") in prompt
    assert not re.search(r"__[A-Z_]+__", prompt)
    assert "mobile-first" in cs._system_prompt("/w/lifetracker", "phone")


def test_cli_gets_the_dashboard_prompt_for_dashboard_and_its_queued_prompts(monkeypatch):
    import asyncio

    prompts = []

    async def fake_exec(*argv, **kwargs):
        prompts.append(argv[argv.index("--system-prompt") + 1])
        raise FileNotFoundError

    monkeypatch.setattr(cs.asyncio, "create_subprocess_exec", fake_exec)

    async def run(**kw):
        return [e async for e in cs.stream_task("hi", "ctx-test", "haiku", "auto", "/tmp", **kw)]

    for kw in ({"source": "dashboard"}, {"source": "queue", "origin": "dashboard"}, {"source": "queue", "origin": "phone"}, {}):
        asyncio.run(run(**kw))
    assert ["Projects tab" in p for p in prompts] == [True, True, False, False]


def test_resume_is_dropped_when_cwd_changes(monkeypatch):
    """A session created in one folder is never resumed from another (the CLI
    keys sessions by project directory)."""
    import asyncio

    cs._agent_sessions["cwd-test"] = "sid-1"
    cs._agent_session_cwd["cwd-test"] = "/tmp/folder-a"
    captured = {}

    async def fake_exec(*argv, **kwargs):
        captured["argv"] = argv
        raise FileNotFoundError  # stop before a real spawn

    monkeypatch.setattr(cs.asyncio, "create_subprocess_exec", fake_exec)

    async def run():
        return [e async for e in cs._stream_task_impl("hi", "cwd-test", "haiku", "auto", "/tmp/folder-b")]

    asyncio.run(run())
    assert "--resume" not in captured["argv"]
    assert "/tmp/folder-b" in " ".join(captured["argv"])

    async def run_same():
        return [e async for e in cs._stream_task_impl("hi", "cwd-test", "haiku", "auto", "/tmp/folder-a")]

    asyncio.run(run_same())
    assert "--resume" in captured["argv"] and "sid-1" in captured["argv"]
    cs.reset_session("cwd-test")
    assert "cwd-test" not in cs._agent_session_cwd


def test_accept_edits_keeps_bash_for_settings_allow_rules(monkeypatch):
    """acceptEdits leaves Bash available so settings allow rules can apply."""
    import asyncio

    captured = {}

    async def fake_exec(*argv, **kwargs):
        captured["argv"] = argv
        raise FileNotFoundError

    monkeypatch.setattr(cs.asyncio, "create_subprocess_exec", fake_exec)

    async def run():
        return [e async for e in cs._stream_task_impl("hi", "ae-test", "haiku", "acceptEdits", "/tmp")]

    asyncio.run(run())
    argv = captured["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert "--disallowedTools" not in argv


def test_stream_task_keeps_running_after_consumer_disconnects(monkeypatch):
    import asyncio

    finished = {"done": False}

    async def fake_impl(prompt, agent_id, model, mode, cwd, source="phone", origin="phone"):
        yield {"type": "status", "message": "Ready"}
        await asyncio.sleep(0.05)
        finished["done"] = True
        yield {"type": "done", "result": "ok"}

    monkeypatch.setattr(cs, "_stream_task_impl", fake_impl)

    async def run():
        gen = cs.stream_task("hi", "detach-test", "haiku", "auto")
        first = await gen.__anext__()
        await gen.aclose()  # the browser went away after the first event
        assert first["type"] == "status"
        await asyncio.sleep(0.2)
        return finished["done"]

    assert asyncio.run(run()) is True


def _write_sessions(rows):
    import json
    import os

    os.makedirs(cs.LOGS_DIR, exist_ok=True)
    with open(os.path.join(cs.LOGS_DIR, "sessions.jsonl"), "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps({"agent_id": "a", "cwd": "/w", **r}) + "\n")


def test_resumed_run_extends_the_thread_it_resumed():
    _write_sessions([
        {"ts": "1", "session_id": "s1", "is_resume": False, "prompt": "first chat", "result": "r1"},
        {"ts": "2", "session_id": "s2", "is_resume": False, "prompt": "second chat", "result": "r2"},
        {"ts": "3", "session_id": "s1", "is_resume": True, "prompt": "legacy back to s1", "result": "r3"},
        {"ts": "4", "session_id": None, "is_resume": False, "mode": "plan", "prompt": "a plan", "result": "p"},
        {"ts": "5", "session_id": "s2", "is_resume": True, "resumed_from": "s2", "prompt": "more s2", "result": "r5"},
        {"ts": "6", "session_id": "s3", "is_resume": True, "resumed_from": "local-x", "prompt": "vscode chat", "result": "r6"},
    ])
    listed = {c["session_id"]: c for c in cs.list_conversations()}
    assert sorted(listed) == ["s1", "s2", "s3"]
    assert listed["s1"]["turn_count"] == 4 and listed["s2"]["turn_count"] == 4 and listed["s3"]["turn_count"] == 2
    turns = cs.open_conversation("b", "s1")
    assert [t["content"] for t in turns if t["role"] == "user"] == ["first chat", "legacy back to s1"]
    assert cs._agent_sessions["b"] == "s1"


def test_early_result_before_more_output_is_not_final(monkeypatch):
    """A resumed session with a background task emits an empty result, then a
    second init and the real turn; only the last result ends the run."""
    import asyncio
    import json

    lines = [
        {"type": "system", "subtype": "init", "session_id": "bg-1", "model": "m", "tools": []},
        {"type": "result", "subtype": "success", "result": "", "num_turns": 0, "total_cost_usd": 0},
        {"type": "system", "subtype": "init", "session_id": "bg-1", "model": "m", "tools": []},
        {"type": "result", "subtype": "success", "result": "real answer", "num_turns": 3, "total_cost_usd": 0.1},
    ]

    class Stdin:
        def write(self, _):
            pass

        async def drain(self):
            pass

        def close(self):
            pass

    class Proc:
        pid, returncode, stdin = 1, 0, Stdin()

        def __init__(self):
            self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
            self.stdout.feed_data("".join(json.dumps(x) + "\n" for x in lines).encode())
            self.stdout.feed_eof()
            self.stderr.feed_eof()

        async def wait(self):
            return 0

    async def fake_exec(*argv, **kwargs):
        return Proc()

    monkeypatch.setattr(cs.asyncio, "create_subprocess_exec", fake_exec)

    async def run():
        return [e async for e in cs._stream_task_impl("hi", "bg-test", "haiku", "auto", "/tmp")]

    events = asyncio.run(run())
    cs.reset_session("bg-test")
    done = [e for e in events if e["type"] == "done"]
    assert done == [{"type": "done", "result": "real answer"}]
    assert events.index(done[0]) > max(i for i, e in enumerate(events) if e["type"] == "meta")
    assert [e["num_turns"] for e in events if e["type"] == "usage"] == [3]


def _forget_agents(monkeypatch):
    for name in ("_agent_sessions", "_agent_session_cwd", "_conversation_history"):
        monkeypatch.setattr(cs, name, {})


def test_restart_gives_each_agent_the_session_of_its_own_last_run(monkeypatch):
    _write_sessions([
        {"ts": "1", "agent_id": "a", "session_id": "s0", "prompt": "a's older chat", "result": "r"},
        {"ts": "2", "agent_id": "a", "session_id": "s1", "prompt": "a's chat", "result": "r"},
        {"ts": "3", "agent_id": "b", "session_id": "s1", "is_resume": True, "resumed_from": "s1", "prompt": "b joins", "result": "r"},
    ])
    _forget_agents(monkeypatch)
    cs.hydrate_state()
    assert cs._agent_sessions == {"a": "s1", "b": "s1"}
    assert [t["content"] for t in cs.get_history("a") if t["role"] == "user"] == ["a's chat", "b joins"]


def test_opened_and_reset_chats_survive_a_restart(monkeypatch):
    _write_sessions([
        {"ts": "1", "agent_id": "a", "session_id": "s1", "prompt": "a's chat", "result": "r"},
        {"ts": "2", "agent_id": "c", "session_id": "s2", "prompt": "c's chat", "result": "r"},
    ])
    _forget_agents(monkeypatch)
    cs.hydrate_state()
    cs.open_conversation("b", "s1")
    cs.reset_session("c")
    _forget_agents(monkeypatch)
    cs.hydrate_state()
    assert cs._agent_sessions == {"a": "s1", "b": "s1"}
    assert cs._agent_session_cwd["b"] == "/w"
    assert [t["content"] for t in cs.get_history("b")] == ["a's chat", "r"]
    assert cs.get_history("c") == []
