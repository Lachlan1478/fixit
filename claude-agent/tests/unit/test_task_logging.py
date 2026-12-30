"""Every prompt and response through the agent lands in logs/, on every exit path."""

import asyncio
import json
import os

import claude_session as cs


def _read(name):
    path = os.path.join(cs.LOGS_DIR, name)
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(l) for l in fh if l.strip()]


def test_prompt_is_logged_before_spawn_and_spawn_failure_writes_a_session_row(monkeypatch):
    async def missing(*argv, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(cs.asyncio, "create_subprocess_exec", missing)

    async def run():
        return [e async for e in cs.stream_task("log me", "logtest", "haiku", "auto", "/tmp", source="dashboard")]

    events = asyncio.run(run())
    assert events[-1]["type"] == "error"
    requested = [e for e in _read("events.jsonl") if e["event"] == "task_requested"]
    assert requested and requested[0]["prompt"] == "log me" and requested[0]["source"] == "dashboard"
    assert requested[0]["mode"] == "auto" and requested[0]["cwd"] == "/tmp"
    rows = _read("sessions.jsonl")
    assert rows and rows[-1]["prompt"] == "log me" and rows[-1]["error"].startswith("claude CLI not found")
    assert rows[-1]["source"] == "dashboard" and rows[-1]["model"] == cs._MODELS["haiku"]


def test_completed_run_logs_prompt_response_model_and_source(monkeypatch):
    class FakeStdin:
        def write(self, data):
            pass

        async def drain(self):
            pass

        def close(self):
            pass

    class FakeStream:
        def __init__(self, lines):
            self.lines = list(lines)

        async def readline(self):
            return self.lines.pop(0) if self.lines else b""

        async def read(self, n=-1):
            return b""

    class FakeProc:
        pid = 1
        returncode = None

        def __init__(self):
            self.stdin = FakeStdin()
            self.stdout = FakeStream([
                json.dumps({"type": "system", "subtype": "init", "session_id": "s-1", "model": "claude-haiku", "tools": []}).encode() + b"\n",
                json.dumps({"type": "system", "subtype": "status", "session_id": "s-1"}).encode() + b"\n",
                json.dumps({"type": "assistant", "session_id": "s-1", "message": {"content": [
                    {"type": "thinking", "thinking": "the user wants pong"},
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/tmp/x.py"}},
                    {"type": "tool_use", "id": "t2", "name": "Write", "input": {"file_path": "/tmp/a b#1.png"}},
                ]}}).encode() + b"\n",
                json.dumps({"type": "user", "session_id": "s-1", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "line1\nline2"}]},
                ]}}).encode() + b"\n",
                json.dumps({"type": "assistant", "session_id": "s-1", "message": {"content": [{"type": "text", "text": "pong"}], "usage": {"input_tokens": 5, "cache_read_input_tokens": 100}}}).encode() + b"\n",
                json.dumps({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {"five_hour": {"utilization": 0.1, "resetsAt": 1}}}}).encode() + b"\n",
                json.dumps({"type": "result", "session_id": "s-1", "result": "pong", "num_turns": 1}).encode() + b"\n",
            ])
            self.stderr = FakeStream([])

        async def wait(self):
            self.returncode = 0
            return 0

        def kill(self):
            self.returncode = -9

    async def fake_exec(*argv, **kwargs):
        return FakeProc()

    monkeypatch.setattr(cs.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(cs.analytics, "record_session", lambda *a, **k: None)

    async def run():
        return [e async for e in cs.stream_task("ping", "logtest2", "fable", "plan", "/tmp", source="dashboard")]

    events = asyncio.run(run())
    assert any(e["type"] == "done" and e["result"] == "pong" for e in events)
    metas = [e for e in events if e["type"] == "meta"]
    assert len(metas) == 1 and metas[0]["model"] == "claude-haiku" and metas[0]["context_window"] == cs.CONTEXT_WINDOW
    assert [e["message"] for e in events if e["type"] == "status"] == ["Ready (haiku · 0 tools)"]
    assert next(e for e in events if e["type"] == "image")["url"] == "/image?path=/tmp/a%20b%231.png"
    assert next(e for e in events if e["type"] == "context")["used"] == 105
    assert next(e for e in events if e["type"] == "limits")["five_hour"]["used_percentage"] == 10
    assert next(e for e in events if e["type"] == "thinking")["content"] == "the user wants pong"
    assert next(e for e in _read("events.jsonl") if e["event"] == "thinking")["content"] == "the user wants pong"
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["name"] == "Read" and result["content"] == "line1\nline2" and result["truncated"] is False
    row = _read("sessions.jsonl")[-1]
    assert (row["prompt"].endswith("Task: ping") or row["prompt"] == "ping")
    assert row["result"] == "pong" and row["assistant_text"] == "pong"
    assert row["source"] == "dashboard" and row["mode"] == "plan" and row["model"] == cs._MODELS["fable"]
    assert row["error"] is None


def test_events_log_rotates_past_size_cap(monkeypatch, tmp_path):
    monkeypatch.setattr(cs, "LOGS_DIR", str(tmp_path))
    monkeypatch.setattr(cs, "EVENTS_ROTATE_BYTES", 10)
    cs._write_jsonl("events.jsonl", {"event": "a", "pad": "x" * 20})
    cs._write_jsonl("events.jsonl", {"event": "b"})
    cs._write_jsonl("sessions.jsonl", {"pad": "x" * 20})
    cs._write_jsonl("sessions.jsonl", {"pad": "y"})
    names = sorted(p.name for p in tmp_path.iterdir())
    assert len([n for n in names if n.startswith("events.")]) == 2
    assert names.count("sessions.jsonl") == 1 and len([n for n in names if n.startswith("sessions.")]) == 1
    assert json.loads((tmp_path / "events.jsonl").read_text())["event"] == "b"


def test_startup_recovers_runs_killed_before_their_session_row(monkeypatch, tmp_path):
    monkeypatch.setattr(cs, "LOGS_DIR", str(tmp_path))
    for e in [
        {"ts": "t1", "agent_id": "a", "event": "task_requested", "prompt": "finished", "resume": None},
        {"ts": "t2", "agent_id": "a", "event": "task_requested", "prompt": "killed", "resume": "s-0", "cwd": "/tmp"},
        {"ts": "t3", "agent_id": "b", "event": "text_block", "text": "other agent"},
        {"ts": "t4", "agent_id": "a", "event": "system_init", "session_id": "s-1"},
        {"ts": "t5", "agent_id": "a", "event": "tool_call", "name": "Bash", "summary": "Running: ls", "input": {}},
        {"ts": "t6", "agent_id": "a", "event": "text_block", "text": "half done"},
    ]:
        cs._write_jsonl("events.jsonl", e)
    cs._write_jsonl("sessions.jsonl", {"ts": "t1", "agent_id": "a", "prompt": "finished"})

    assert cs.recover_cut_off_runs() == 1
    assert cs.recover_cut_off_runs() == 0
    row = _read("sessions.jsonl")[-1]
    assert row["prompt"] == "killed" and row["result"] == "half done" and row["interrupted"] is True
    assert row["session_id"] == "s-1" and row["resumed_from"] == "s-0" and row["tools_used"] == ["Bash"]
    assert cs._reconstruct_conversations()[-1]["turns"][-1]["content"] == "half done"
