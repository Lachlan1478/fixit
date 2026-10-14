"""Write the next prompt Gaz would type, given Claude's last message."""
import json, os, subprocess, sys, time

import ledger

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
BATCH = 8
GENERIC = "You are a software developer using Claude Code, an AI coding assistant. Given its last message, write the next message you would send it. Write only the message."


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
    return json.loads(out[out.index("["):out.rindex("]") + 1])


def train_pairs():
    rows = [json.loads(l) for l in open(os.path.join(DATA, "corpus.jsonl"))]
    return [r for r in rows if r["split"] == "train" and r["kind"] == "typed"]


def generate(rows, mode="persona"):
    """Return one predicted next prompt per row ({prev, project}); mode is persona or the generic baseline."""
    system = GENERIC if mode == "generic" else open(os.path.join(HERE, "profile.md")).read()
    system += '\n\nYou get several numbered situations. Return ONLY a JSON array: [{"id": <id>, "message": "<the next message>"}].'
    out = []
    for start in range(0, len(rows), BATCH):
        items = []
        for n, row in enumerate(rows[start:start + BATCH]):
            prev = row["prev"]
            item = f"### id {n}\nProject folder: {row.get('project') or 'unknown'}\n"
            item += f"Claude's last message (tail): {prev[-1500:]!r}" if prev.strip() else "This is the first message of a new session."
            items.append(item)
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


if __name__ == "__main__":
    row = {"prev": sys.stdin.read(), "project": sys.argv[1] if len(sys.argv) > 1 else ""}
    message = generate([row])[0]
    print(json.dumps({"message": message, "confidence": confidence([row], [message])[0]}))
