"""
UI interaction tests — tabs, model selector, chips, feed controls.

All API calls are mocked; these tests exercise purely client-side JS behavior.
"""

import json

import pytest
from playwright.sync_api import expect


def _done_sse() -> str:
    return "data: " + json.dumps({"type": "done", "result": "ok"}) + "\n\n"


# ── Agent tabs ────────────────────────────────────────────────────────────────

@pytest.mark.ui
def test_tab_switch(ui_page):
    """Adding an agent activates it; clicking 'default' switches back."""
    ui_page.locator("#menu-btn").click()  # agent tabs live in the Explorer drawer
    ui_page.on("dialog", lambda d: d.accept("frontend"))
    ui_page.locator(".tab-add").click()

    frontend_tab = ui_page.locator(".agent-tab[data-agent='frontend']")
    default_tab  = ui_page.locator(".agent-tab[data-agent='default']")

    expect(frontend_tab).to_have_class("agent-tab active")

    default_tab.click()
    expect(default_tab).to_have_class("agent-tab active")
    expect(frontend_tab).not_to_have_class("active")


@pytest.mark.ui
def test_add_tab(ui_page):
    """Clicking '+' and confirming a name creates a new active tab."""
    ui_page.locator("#menu-btn").click()  # agent tabs live in the Explorer drawer
    ui_page.on("dialog", lambda d: d.accept("mybot"))
    ui_page.locator(".tab-add").click()

    new_tab = ui_page.locator(".agent-tab[data-agent='mybot']")
    expect(new_tab).to_be_visible(timeout=3_000)
    expect(new_tab).to_have_class("agent-tab active")


# ── Model selector ────────────────────────────────────────────────────────────

@pytest.mark.ui
def test_model_selector(ui_page):
    """Opening the extras drawer and clicking 'Haiku' activates that model."""
    ui_page.locator("#extras-btn").click()
    haiku_btn = ui_page.locator(".model-btn[data-model='haiku']")
    expect(haiku_btn).to_be_visible()

    haiku_btn.click()

    expect(haiku_btn).to_have_class("model-btn active")
    expect(ui_page.locator(".model-btn[data-model='sonnet']")).not_to_have_class("active")
    # let variables are NOT window properties; verify via bare name
    assert ui_page.evaluate("() => _model") == "haiku"


@pytest.mark.ui
def test_model_selector_opus_default(ui_page):
    """Opus is active by default (the most capable model)."""
    ui_page.locator("#extras-btn").click()
    expect(ui_page.locator(".model-btn[data-model='opus']")).to_have_class("model-btn active")


# ── Quick-action chips ────────────────────────────────────────────────────────

@pytest.mark.ui
def test_chip_fills_textarea(ui_page):
    """Clicking 'Fix last error' chip fills the textarea with the correct text."""
    ui_page.locator("#extras-btn").click()
    ui_page.locator(".extras-chip", has_text="Fix last error").click()

    expect(ui_page.locator("#prompt")).to_have_value("Fix the last error")


@pytest.mark.ui
def test_chip_explain(ui_page):
    ui_page.locator("#extras-btn").click()
    ui_page.locator(".extras-chip", has_text="Explain").click()
    expect(ui_page.locator("#prompt")).to_have_value("Explain what you just did")


# ── Feed controls ─────────────────────────────────────────────────────────────

@pytest.mark.ui
def test_clear_feed(ui_page, route_task_sse):
    """After injecting a feed item, clicking Clear leaves only the empty state."""
    route_task_sse(ui_page, [{"type": "done", "result": "hello"}])
    ui_page.locator("#prompt").fill("hello")
    ui_page.locator("#send-btn").click()
    ui_page.wait_for_selector(".feed-item.done", timeout=5_000)

    # Clear the terminal via its toolbar button
    ui_page.locator("#clear-feed-btn").click()

    expect(ui_page.locator(".feed-empty")).to_be_visible()
    expect(ui_page.locator(".feed-item")).to_have_count(0)


# ── Enter submits / Shift+Enter newline ───────────────────────────────────────

@pytest.mark.ui
def test_enter_submits(ui_page, route_task_sse):
    """Pressing Enter in the prompt textarea submits the form."""
    route_task_sse(ui_page, [{"type": "done", "result": "submitted"}])
    ui_page.locator("#prompt").fill("do the thing")
    ui_page.locator("#prompt").press("Enter")
    ui_page.wait_for_selector(".feed-item.done", timeout=8_000)

    expect(ui_page.locator(".feed-item.done").first).to_be_visible()


@pytest.mark.ui
def test_shift_enter_newline(ui_page):
    """Shift+Enter inserts a newline without submitting."""
    ta = ui_page.locator("#prompt")
    ta.fill("line one")
    ta.press("Shift+Enter")
    ta.type("line two")

    value = ta.input_value()
    assert "\n" in value
    # Send button should still be enabled (no request was made)
    expect(ui_page.locator("#send-btn")).to_be_enabled()


# ── Reset clears UI ───────────────────────────────────────────────────────────

@pytest.mark.ui
def test_reset_clears_ui(ui_page, route_task_sse):
    """Clicking Reset calls /reset_memory and clears feed + history."""
    # Inject a feed item first
    route_task_sse(ui_page, [{"type": "done", "result": "pre-reset"}])
    ui_page.locator("#prompt").fill("pre-reset task")
    ui_page.locator("#send-btn").click()
    ui_page.wait_for_selector(".feed-item.done", timeout=5_000)

    # Mock /reset_memory
    ui_page.route("**/reset_memory", lambda r: r.fulfill(
        status=200,
        content_type="application/json",
        body=json.dumps({"agent_id": "default", "status": "reset"}),
    ))

    # Reset now asks for confirmation before clearing the conversation.
    ui_page.on("dialog", lambda d: d.accept())
    ui_page.locator("#reset-btn").click()

    # Feed should be cleared (empty state or only the "Session" done item)
    expect(ui_page.locator("#history-list .history-empty")).to_be_visible(timeout=3_000)


# ── Busy runs: client-side queue, stop, re-attach ─────────────────────────────

@pytest.mark.ui
def test_enter_while_busy_queues_then_runs_after_the_run(ui_page, route_task_sse):
    route_task_sse(ui_page, [{"type": "done", "result": "queued ran"}])
    ui_page.evaluate("() => { _running.set('default', 999); updateBusy(); }")
    expect(ui_page.locator("#stop-btn")).to_be_visible()

    ui_page.locator("#prompt").fill("next thing")
    ui_page.locator("#prompt").press("Enter")
    expect(ui_page.locator("#local-queue .lq-item")).to_have_text("❯ next thing×")
    expect(ui_page.locator(".feed-item.done")).to_have_count(0)

    ui_page.evaluate("() => endRun('default', 999)")
    expect(ui_page.locator(".feed-item.done")).to_contain_text("queued ran")
    expect(ui_page.locator("#local-queue .lq-item")).to_have_count(0)
    expect(ui_page.locator("#stop-btn")).to_be_hidden()


@pytest.mark.ui
def test_stop_hands_queued_prompts_back(ui_page):
    stopped = []
    ui_page.route("**/task/stop/**", lambda r: (stopped.append(r.request.url), r.fulfill(status=200, content_type="application/json", body='{"stopped": true}')))
    ui_page.evaluate("() => { _running.set('default', 999); updateBusy(); }")
    for p in ("first", "second"):
        ui_page.locator("#prompt").fill(p)
        ui_page.locator("#prompt").press("Enter")

    ui_page.locator("#stop-btn").click()

    expect(ui_page.locator("#prompt")).to_have_value("first\n\nsecond")
    expect(ui_page.locator("#local-queue .lq-item")).to_have_count(0)
    assert stopped and stopped[0].endswith("/task/stop/default")


@pytest.mark.ui
def test_reattaches_to_a_run_in_flight(ui_page):
    ui_page.route("**/history/**", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"history": [], "running": "long job"})))
    ui_page.route("**/task/live/**", lambda r: r.fulfill(status=200, headers={"Content-Type": "text/event-stream"}, body=(
        "data: " + json.dumps({"type": "tool", "name": "Bash", "summary": "Running tests"}) + "\n\n" + _done_sse())))

    ui_page.evaluate("() => loadHistory()")

    expect(ui_page.locator(".feed-item.prompt")).to_contain_text("long job")
    expect(ui_page.locator(".feed-item.tool")).to_contain_text("Running tests")
    expect(ui_page.locator(".feed-item.done")).to_be_visible()
    expect(ui_page.locator("#stop-btn")).to_be_hidden()


@pytest.mark.ui
def test_accept_plan_runs_the_refined_plan_not_the_prompt(ui_page):
    sent = []
    ui_page.route("**/task", lambda r: (sent.append(r.request.post_data_json), r.fulfill(status=200, headers={"Content-Type": "text/event-stream"}, body=_done_sse())))
    ui_page.evaluate("() => { selectMode('plan'); _planOrigPrompt = 'original ask'; showPlanOverlay('1. refined step'); }")

    ui_page.locator("#plan-overlay button", has_text="Accept").click()

    expect(ui_page.locator(".feed-item.done")).to_be_visible()
    assert sent[0]["prompt"] == "Carry out this plan:\n\n1. refined step" and sent[0]["mode"] == "auto"


@pytest.mark.ui
def test_settings_survive_reload(ui_page):
    ui_page.evaluate("() => { selectModel('haiku'); selectMode('acceptEdits'); }")
    ui_page.reload()
    ui_page.wait_for_load_state("networkidle")
    assert ui_page.evaluate("() => [_model, _mode]") == ["haiku", "acceptEdits"]
    expect(ui_page.locator("#sb-model")).to_have_text("haiku")


@pytest.mark.ui
def test_opening_a_busy_session_shows_the_error(ui_page):
    ui_page.route("**/sessions/open", lambda r: r.fulfill(status=409, content_type="application/json", body=json.dumps({"detail": "This agent is running a task"})))
    ui_page.evaluate("() => openPastChat({session_id: 'abc', title: 't'}, false)")
    expect(ui_page.locator("#toast")).to_contain_text("This agent is running a task")
