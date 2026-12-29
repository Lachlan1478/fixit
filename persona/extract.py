"""Build data/corpus.jsonl of (previous assistant output, Gaz's prompt) turn pairs."""
import glob, json, os, re

HOME = os.path.expanduser("~")
OUT = os.path.join(os.path.dirname(__file__), "data", "corpus.jsonl")
SESSIONS = os.path.join(os.path.dirname(__file__), "..", "claude-agent", "logs", "sessions.jsonl")
HUMAN_AGENTS = re.compile(r"^(desktop|default)")
PREV_CHARS = 1500
HOLDOUT = 0.2
# Frozen at the start of the persona work so splits and labels stay reproducible.
CUTOFF = "2026-10-13T10:40"
# Phrases that only automation and agent-server smoke tests send.
BOT = re.compile(r"^You are (running|reading|extracting|transcribing|preparing)|^This session is being continued from a previous conversation"
                 r"|Use the Bash tool|Run exactly this shell command|reply with (only|exactly)|no tools|stop.button|queue-check|^Run `sleep|allowed\.py|lt-demo\.md|the Write tool|^Your previous run in this repo|^You are (the \w+ page team|management of the)", re.I)


def clean(text):
    text = re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S)
    if text.startswith("PLAN MODE:") and "\nTask: " in text:
        text = text.split("\nTask: ", 1)[1]
    return text.strip()


def keep(text):
    return text and not text.startswith(("/", "<", "[Image", "[Request interrupted")) and not BOT.search(text)


def user_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list) and not any(b.get("type") == "tool_result" for b in content):
        return "\n".join(b.get("text", "") for b in content if b.get("type") == "text")
    return ""


def from_claude_projects():
    for path in glob.glob(f"{HOME}/.claude/projects/-Users-gazmart*/*.jsonl"):
        project = os.path.basename(os.path.dirname(path)).replace("-Users-gazmart-code-", "").replace("-Users-gazmart-code", "code")
        prev = ""
        for line in open(path, errors="ignore"):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("isSidechain"):
                continue
            msg = e.get("message") or {}
            if e.get("type") == "assistant":
                texts = [b.get("text", "") for b in msg.get("content", []) if isinstance(b, dict) and b.get("type") == "text"]
                if texts:
                    prev = "\n".join(texts)
            elif e.get("type") == "user" and not e.get("isMeta"):
                text = clean(user_text(msg.get("content")))
                if keep(text):
                    yield {"ts": e.get("timestamp"), "session": e.get("sessionId"), "project": project,
                           "source": "cc", "prev": prev[-PREV_CHARS:], "prompt": text}


def from_agent_sessions():
    last = {}
    for line in open(SESSIONS):
        r = json.loads(line)
        if not HUMAN_AGENTS.match(r["agent_id"]):
            continue
        text = clean(r.get("prompt") or "")
        if keep(text):
            yield {"ts": r["ts"], "session": r.get("session_id"), "project": "agent:" + r["agent_id"],
                   "source": "agent", "prev": last.get(r["agent_id"], "")[-PREV_CHARS:], "prompt": text}
        last[r["agent_id"]] = r.get("result") or ""


def main():
    rows = list(from_claude_projects())
    # Projects-tab runs are also Claude Code sessions; take an agent row only when its session file is gone.
    seen = {(r["session"], r["prompt"]) for r in rows}
    rows += [r for r in from_agent_sessions() if (r["session"], r["prompt"]) not in seen]
    rows = sorted((r for r in rows if (r["ts"] or "") < CUTOFF), key=lambda r: r["ts"] or "")
    # Whole sessions, latest first, go to holdout until it holds HOLDOUT of all pairs.
    sizes = {}
    for r in rows:
        sizes[r["session"]] = sizes.get(r["session"], 0) + 1
    holdout, n = set(), 0
    for sid in reversed(list(sizes)):
        if n >= HOLDOUT * len(rows):
            break
        holdout.add(sid)
        n += sizes[sid]
    for r in rows:
        r["split"] = "holdout" if r["session"] in holdout else "train"
        # Prompts this long are specs drafted elsewhere and pasted in, not his own voice.
        r["id"] = f"{r['session']}|{r['ts']}"
        r["kind"] = "pasted" if len(r["prompt"]) > 1000 else "typed"
    with open(OUT, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    print(f"{len(rows)} pairs -> {OUT}")


if __name__ == "__main__":
    main()
