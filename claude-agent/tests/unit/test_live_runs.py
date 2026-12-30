"""Re-attaching to an in-flight run."""

import asyncio

import claude_session as cs


def test_live_run_records_events_and_expires(monkeypatch):
    async def fake_impl(prompt, agent_id, model, mode, cwd, source="phone", origin="phone"):
        yield {"type": "status", "message": "Ready"}
        await asyncio.sleep(0.05)
        yield {"type": "done", "result": "ok"}

    monkeypatch.setattr(cs, "_stream_task_impl", fake_impl)

    async def run():
        gen = cs.stream_task("hi", "live-test", "haiku", "auto")
        first = await gen.__anext__()
        live = cs.get_live_run("live-test")
        assert live is not None and live.events[0] == first and not live.done
        await gen.aclose()  # consumer gone; the run carries on
        await asyncio.sleep(0.2)
        events, done = cs.get_live_run("live-test").snapshot()
        return events, done

    events, done = asyncio.run(run())
    assert done and [e["type"] for e in events] == ["status", "done"]
    cs._live_runs["live-test"].finished_at -= cs.LIVE_RUN_TTL_S + 1
    assert cs.get_live_run("live-test") is None


def test_second_prompt_announces_it_is_waiting_for_the_lock(monkeypatch):
    async def slow_impl(prompt, agent_id, model, mode, cwd, source="phone", origin="phone"):
        await asyncio.sleep(0.2)
        yield {"type": "done", "result": prompt}

    monkeypatch.setattr(cs, "_stream_task_impl", slow_impl)

    async def run():
        first = cs.stream_task("one", "lock-test", "haiku", "auto")
        task = asyncio.ensure_future(first.__anext__())
        await asyncio.sleep(0.05)
        second = cs.stream_task("two", "lock-test", "haiku", "auto")
        head = await second.__anext__()
        await task
        rest = [e async for e in second]
        return head, rest

    head, rest = asyncio.run(run())
    assert head["type"] == "status" and "Waiting for the previous run" in head["message"]
    assert rest[-1] == {"type": "done", "result": "two"}


class _BlockingProc:
    """A claude process that stays silent until killed."""

    pid = 4242

    def __init__(self):
        self.returncode = None
        self._killed = asyncio.Event()
        outer = self

        class Stdin:
            def write(self, data):
                pass

            async def drain(self):
                pass

            def close(self):
                pass

        class Stdout:
            async def readline(self):
                await outer._killed.wait()
                return b""

            async def read(self, n=-1):
                await outer._killed.wait()
                return b""

        self.stdin, self.stdout, self.stderr = Stdin(), Stdout(), Stdout()

    def kill(self):
        self.returncode = -9
        self._killed.set()

    async def wait(self):
        await self._killed.wait()
        return self.returncode


def test_stop_kills_the_process_and_records_an_interrupted_run(monkeypatch):
    import json
    import os

    async def fake_exec(*argv, **kwargs):
        return _BlockingProc()

    monkeypatch.setattr(cs.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(cs.analytics, "record_session", lambda *a, **k: None)

    async def run():
        assert cs.stop_run("stop-test") is False
        gen = cs.stream_task("long job", "stop-test", "haiku", "auto", "/tmp")
        task = asyncio.ensure_future(gen.__anext__())
        await asyncio.sleep(0.05)
        assert cs.is_busy("stop-test")
        assert cs.stop_run("stop-test") is True
        events = [await task] + [e async for e in gen]
        return events

    events = asyncio.run(run())
    assert events[-1] == {"type": "error", "message": "Stopped by user"}
    assert not cs.is_busy("stop-test") and cs.stop_run("stop-test") is False
    assert cs.get_live_run("stop-test").done
    with open(os.path.join(cs.LOGS_DIR, "sessions.jsonl"), encoding="utf-8") as fh:
        row = [json.loads(l) for l in fh][-1]
    assert row["prompt"] == "long job" and row["interrupted"] is True and row["exit_code"] == -9
    assert cs.get_history("stop-test")[-1]["content"] == "long job"


def test_waiting_status_belongs_to_the_new_run(monkeypatch):
    async def slow_impl(prompt, agent_id, model, mode, cwd, source="phone", origin="phone"):
        await asyncio.sleep(0.1)
        yield {"type": "done", "result": prompt}

    monkeypatch.setattr(cs, "_stream_task_impl", slow_impl)

    async def run():
        first = cs.stream_task("one", "wait-live", "haiku", "auto")
        task = asyncio.ensure_future(first.__anext__())
        await asyncio.sleep(0.02)
        second = cs.stream_task("two", "wait-live", "haiku", "auto")
        head = await second.__anext__()
        live = cs.get_live_run("wait-live")
        assert live.events == [head] and not live.done
        await task
        return [e async for e in second], live

    rest, live = asyncio.run(run())
    assert live.events[-1] == rest[-1] == {"type": "done", "result": "two"}


def test_every_follower_wakes_on_each_event():
    async def run():
        live = cs.LiveRun()
        before = live.changed
        live.add({"type": "text", "content": "x"})
        assert before.is_set() and not live.changed.is_set()

    asyncio.run(run())


def test_limit_hit_is_queued_even_after_the_client_left(monkeypatch):
    from datetime import datetime, timedelta, timezone

    import rate_limit as rl

    reset = datetime.now(timezone.utc) + timedelta(hours=1)

    async def impl(prompt, agent_id, model, mode, cwd, source="phone", origin="phone"):
        yield {"type": "status", "message": "Ready"}
        await asyncio.sleep(0.05)
        yield {"type": "rate_limited", "reset_at": reset.isoformat(), "message": "limit"}

    monkeypatch.setattr(cs, "_stream_task_impl", impl)

    async def run():
        gen = cs.stream_task("keep me", "rl-gone", "opus", "auto", "/tmp")
        await gen.__anext__()
        await gen.aclose()
        await asyncio.sleep(0.2)
        state = rl.get_state()
        queued = [(e["prompt"], e["agent_id"], e["model"], e["cwd"]) for e in state.queue]
        live_last = cs.get_live_run("rl-gone").events[-1]
        if state._watch_task:
            state._watch_task.cancel()
        return state.is_limited, queued, live_last

    limited, queued, last = asyncio.run(run())
    assert limited and queued == [("continue", "rl-gone", "opus", "/tmp")]
    assert last["queued"] == 1 and last["queued_id"]


def test_queue_runs_are_not_requeued_by_the_pump(monkeypatch):
    import rate_limit as rl

    async def impl(prompt, agent_id, model, mode, cwd, source="phone", origin="phone"):
        yield {"type": "rate_limited", "reset_at": "2099-01-01T00:00:00+00:00", "message": "limit"}

    monkeypatch.setattr(cs, "_stream_task_impl", impl)

    async def run():
        return [e async for e in cs.stream_task("q", "rl-queue", "opus", "auto", "/tmp", source="queue")]

    events = asyncio.run(run())
    assert "queued_id" not in events[0] and rl.get_state().queue == []


def test_silent_tool_call_is_not_an_idle_timeout(monkeypatch):
    import json

    lines = [
        {"type": "assistant", "session_id": "s", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "make"}}]}},
        None,
        {"type": "user", "session_id": "s", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}},
        {"type": "result", "session_id": "s", "result": "built"},
    ]

    class Proc(_BlockingProc):
        def __init__(self):
            super().__init__()
            outer = self

            class Stdout:
                async def readline(self):
                    if not lines:
                        return b""
                    line = lines.pop(0)
                    if line is None:
                        await asyncio.sleep(0.15)
                        line = lines.pop(0)
                    return json.dumps(line).encode() + b"\n"

                async def read(self, n=-1):
                    return b""

            self.stdout, self.stderr = Stdout(), Stdout()

        async def wait(self):
            self.returncode = 0
            return 0

    async def fake_exec(*argv, **kwargs):
        return Proc()

    monkeypatch.setattr(cs.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(cs.analytics, "record_session", lambda *a, **k: None)
    monkeypatch.setenv("CLAUDE_IDLE_TIMEOUT_S", "0.05")

    async def run():
        return [e async for e in cs.stream_task("build", "idle-tool", "haiku", "auto", "/tmp")]

    events = asyncio.run(run())
    assert not any(e["type"] == "error" for e in events)
    assert events[-1] == {"type": "done", "result": "built"}


def test_history_carries_the_events_a_run_streamed(monkeypatch):
    async def fake_exec(*argv, **kwargs):
        return _BlockingProc()

    monkeypatch.setattr(cs.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(cs.analytics, "record_session", lambda *a, **k: None)

    async def run():
        gen = cs.stream_task("long job", "events-test", "haiku", "auto", "/tmp")
        task = asyncio.ensure_future(gen.__anext__())
        await asyncio.sleep(0.05)
        cs.stop_run("events-test")
        return [await task] + [e async for e in gen]

    events = asyncio.run(run())
    assert "events" not in cs.get_history("events-test")[0]
    turns = cs.history_with_events("events-test")
    assert turns[0]["content"] == "long job" and turns[0]["events"] == events
    assert all("events" not in t for t in turns[1:])
    # The files outlive the process, so a restarted server still finds them.
    cs._conversation_history["other-agent"] = [{"role": "user", "content": "long job", "ts": turns[0]["ts"]}]
    assert cs.history_with_events("other-agent")[0]["events"] == events


def test_history_events_stop_at_the_byte_budget(monkeypatch):
    cs._save_transcript("2026-01-01T00:00:00+00:00", [{"type": "text", "content": "old " * 50}])
    cs._save_transcript("2026-01-02T00:00:00+00:00", [{"type": "text", "content": "mid " * 50}])
    cs._save_transcript("2026-01-03T00:00:00+00:00", [{"type": "text", "content": "new " * 50}])
    cs._conversation_history["budget-test"] = [
        {"role": "user", "content": "one", "ts": "2026-01-01T00:00:00+00:00"},
        {"role": "user", "content": "two", "ts": "2026-01-02T00:00:00+00:00"},
        {"role": "user", "content": "never saved", "ts": "2026-01-02T12:00:00+00:00"},
        {"role": "user", "content": "three", "ts": "2026-01-03T00:00:00+00:00"},
    ]
    monkeypatch.setattr(cs, "HISTORY_EVENTS_BYTES", 500)
    assert ["events" in t for t in cs.history_with_events("budget-test")] == [False, True, False, True]
    # The newest run always comes whole, however large.
    monkeypatch.setattr(cs, "HISTORY_EVENTS_BYTES", 10)
    assert ["events" in t for t in cs.history_with_events("budget-test")] == [False, False, False, True]


def test_plan_runs_save_no_transcript(monkeypatch):
    import os

    async def fake_exec(*argv, **kwargs):
        return _BlockingProc()

    monkeypatch.setattr(cs.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(cs.analytics, "record_session", lambda *a, **k: None)

    async def run():
        gen = cs.stream_task("think", "plan-test", "haiku", "plan", "/tmp")
        task = asyncio.ensure_future(gen.__anext__())
        await asyncio.sleep(0.05)
        cs.stop_run("plan-test")
        return [await task] + [e async for e in gen]

    asyncio.run(run())
    assert not os.path.exists(os.path.join(cs.LOGS_DIR, "transcripts"))
