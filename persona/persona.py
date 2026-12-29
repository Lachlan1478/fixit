"""Write the next prompt Gaz would type, given Claude's last message."""
import json, os, subprocess, sys, time

import ledger

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
BATCH = 8
HISTORY_CHARS = 6000
# The persona this one must beat; bump when a new version is promoted.
BASELINE_COMMIT = "48aa52f914"
GENERIC = "You are a software developer using Claude Code, an AI coding assistant. Given the session, write the next message you would send it. Make a substantive move; never just say continue or ask for a status update. Write only the message."


def ask(text, model="sonnet", system=None, caller="cli"):
    """One tool-free `claude -p` call on the user's subscription, logged to data/calls.jsonl."""
    cmd = ["claude", "-p", "--model", model, "--tools", "", "--no-session-persistence"]
    if system:
        cmd += ["--system-prompt", system]
    for attempt in range(3):
        run = subprocess.run(cmd, input=text, capture_output=True, text=True, timeout=900, cwd="/tmp")
        ledger.log_call(model, system, text, run.stdout or run.stderr, caller)
        if run.returncode == 0 and "[" in run.stdout:
            return run.stdout
        time.sleep(30 * (attempt + 1))
    raise RuntimeError(f"claude -p failed: {run.stdout[-300:]} {run.stderr[-300:]}")


def parse_array(out):
    """The first JSON array in a model reply; models sometimes add a second-guess array after it."""
    return json.JSONDecoder().raw_decode(out[out.index("["):])[0]


def train_pairs():
    rows = [json.loads(l) for l in open(os.path.join(DATA, "corpus.jsonl"))]
    return [r for r in rows if r["split"] == "train" and r["kind"] == "typed"]


def with_history(rows, corpus):
    """Add each row's session so far: earlier prompts and Claude's replies, oldest first, ending with Claude's latest message."""
    by_session = {}
    for r in corpus:
        by_session.setdefault(r["session"], []).append(r)
    out = []
    for row in rows:
        earlier = [r for r in by_session.get(row["session"], []) if r["ts"] < row["ts"]]
        replies = [r["prev"] for r in earlier[1:]] + [row["prev"]]
        turns = [f"Gaz: {a['prompt'][:500]}\nClaude: {reply[-700:]}" for a, reply in zip(earlier[:-1], replies)]
        if earlier:
            turns.append(f"Gaz: {earlier[-1]['prompt'][:500]}\nClaude: {row['prev'][-1500:]}")
        out.append({**row, "history": "\n\n".join(turns)[-HISTORY_CHARS:]})
    return out


def baseline_profile():
    repo = os.path.dirname(HERE)
    return subprocess.run(["git", "-C", repo, "show", f"{BASELINE_COMMIT}:persona/profile.md"], capture_output=True, text=True, check=True).stdout


FORMAT = '\n\nYou get several numbered items. Return ONLY a JSON array: [{"id": <id>, "message": "<text>"}].'
VOICE_SECTIONS = ("## Voice", "## Don't")
DECIDE = ("\n\nFirst decide the move only: in one plain sentence, say what Gaz should ask Claude to do next and why it matters to him. "
          "Think like him about the substance: his goals in this session, what he cares about, what he would check. Ignore how he phrases things.")
VOICE = "Rewrite each decided move as the message Gaz would actually type. Keep the substance; change only the wording, length and tone."


def profile_parts():
    """Split profile.md into what Gaz decides (everything else) and how he writes (Voice and Don't)."""
    decide, voice = [], []
    for part in open(os.path.join(HERE, "profile.md")).read().split("\n## "):
        (voice if ("## " + part).startswith(VOICE_SECTIONS) else decide).append(part)
    return "\n## ".join(decide), "## " + "\n## ".join(voice)


def generate(rows, mode="persona"):
    """Return one predicted next prompt per row; persona and generic see the session history, baseline (the previous persona) only Claude's last message."""
    system = {"generic": GENERIC, "baseline": baseline_profile()}.get(mode) or open(os.path.join(HERE, "profile.md")).read()
    system += FORMAT
    out = []
    for start in range(0, len(rows), BATCH):
        items = []
        for n, row in enumerate(rows[start:start + BATCH]):
            prev = row["prev"]
            item = f"### id {n}\nProject folder: {row.get('project') or 'unknown'}\n"
            if row.get("history") and mode != "baseline":
                item += f"Session so far, oldest first:\n{row['history']}"
            else:
                item += f"Claude's last message (tail): {prev[-1500:]!r}" if prev.strip() else "This is the first message of a new session."
            items.append(item)
        if mode == "persona":
            decide, voice = profile_parts()
            moves = {x["id"]: x["message"] for x in parse_array(ask("\n\n".join(items), system=decide + DECIDE + FORMAT, caller="generate:decide"))}
            items = [f"### id {n}\nDecided move: {moves.get(n, '')}" for n in range(len(items))]
            system = voice + "\n\n" + VOICE + FORMAT
        result = {x["id"]: x["message"] for x in parse_array(ask("\n\n".join(items), system=system, caller=f"generate:{mode}"))}
        out += [result.get(n, "") for n in range(len(items))]
    return out


CONFIDENCE = """For each item: what Claude last said to Gaz, and a guess at Gaz's next message.
Give the probability (0-1) that his real next message makes the same move as the guess (continue, approve, ask status, verify, report a problem, question, refine, new task, ship).
High only when the situation dictates the move (Claude was cut off; Claude asked a yes/no on something he requested). Low when he could plausibly pivot or ask something else.
Return ONLY a JSON array: [{{"id": <id>, "confidence": <0-1>}}]

{items}"""


def confidence(rows, messages):
    """Separate scoring call per batch, so asking for confidence cannot change what generate() writes."""
    system = open(os.path.join(HERE, "profile.md")).read()
    out = []
    for start in range(0, len(rows), BATCH):
        items = [f"### id {n}\nClaude's last message (tail): {row['prev'][-1500:]!r}\nGuess: {msg!r}"
                 for n, (row, msg) in enumerate(zip(rows[start:start + BATCH], messages[start:start + BATCH]))]
        result = {x["id"]: float(x["confidence"]) for x in parse_array(ask(CONFIDENCE.format(items="\n\n".join(items)), system=system, caller="confidence"))}
        out += [result.get(n, 0.0) for n in range(len(items))]
    return out


CLAIMS = """For each item: the session so far, and a message written as if Gaz sent it to Claude.
Does the message state or imply that Gaz has already done something that the session does not show him doing (connected an account, ran, selected, pushed, installed, fixed, approved, tested something himself)? Asking Claude to do or check something is not a claim.
Return ONLY a JSON array: [{{"id": <id>, "claims_action": true|false}}]

{items}"""


def claims_action(rows, messages):
    """True per message that asserts an action Gaz has not taken; L3 must suppress these."""
    out = []
    for start in range(0, len(rows), BATCH):
        items = [f"### id {n}\nSession (tail): {(row.get('history') or row['prev'])[-2000:]!r}\nMessage: {msg!r}"
                 for n, (row, msg) in enumerate(zip(rows[start:start + BATCH], messages[start:start + BATCH]))]
        result = {x["id"]: bool(x["claims_action"]) for x in parse_array(ask(CLAIMS.format(items="\n\n".join(items)), caller="claims_action"))}
        out += [result.get(n, False) for n in range(len(items))]
    return out


if __name__ == "__main__":
    row = {"prev": sys.stdin.read(), "project": sys.argv[1] if len(sys.argv) > 1 else ""}
    message = generate([row])[0]
    print(json.dumps({"message": message, "confidence": confidence([row], [message])[0], "claims_action": claims_action([row], [message])[0]}))
