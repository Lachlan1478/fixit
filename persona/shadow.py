"""L2 shadow: for each prompt Gaz typed after the corpus freeze, log what the persona would have sent and score it.

Read-only: it never sends anything to a session. Uses only the session up to each prompt, so scoring after the
fact is the same test as predicting live. Writes data/shadow.jsonl.
"""
import fcntl, json, os, sys

from evaluate import CONTROL, SENSIBLE, resent
from extract import CUTOFF, from_agent_sessions, from_claude_projects
from label import label_batch
from persona import DATA, ask, claims_action, generate, parse_array, with_history

SHADOW = os.path.join(DATA, "shadow.jsonl")
MAX_PER_RUN = 48
PASTED_CHARS = 1000


def live_rows():
    rows = list(from_claude_projects())
    seen = {(r["session"], r["prompt"]) for r in rows}
    rows += [r for r in from_agent_sessions() if (r["session"], r["prompt"]) not in seen]
    rows.sort(key=lambda r: r["ts"] or "")
    for r in rows:
        r["id"] = f"{r['session']}|{r['ts']}"
    return rows


def shadowed():
    return [json.loads(l) for l in open(SHADOW)] if os.path.exists(SHADOW) else []


def score(rows, guesses):
    """1-5 sensible-move score for each guess, with Gaz's real prompt shown as one example of a good move."""
    out = []
    for start in range(0, len(rows), 6):
        items = [f"### id {n}\nSESSION (tail): {r['history'][-2500:] or r['prev'][-1500:]}\nREAL NEXT: {r['prompt'][:400]!r}\nA: {g[:500]!r}"
                 for n, (r, g) in enumerate(zip(rows[start:start + 6], guesses[start:start + 6]))]
        got = {x["id"]: (x.get("scores") or {}).get("A") for x in parse_array(ask(SENSIBLE.format(items="\n\n".join(items)), caller="shadow:sensible"))}
        out += [got.get(n) for n in range(len(items))]
    return out


def run():
    rows = live_rows()
    done = {s["id"] for s in shadowed()}
    todo = [r for r in rows if (r["ts"] or "") >= CUTOFF and r["id"] not in done and len(r["prompt"]) <= PASTED_CHARS][:MAX_PER_RUN]
    if not todo:
        return 0
    todo = with_history(todo, rows)
    guesses = generate(todo)
    claims = claims_action(todo, guesses)
    real = label_batch([(i, r) for i, r in enumerate(todo)])
    mine = label_batch([(i, dict(r, prompt=g)) for i, (r, g) in enumerate(zip(todo, guesses))])
    control = [real[i]["intent"] in CONTROL or resent(r, rows) for i, r in enumerate(todo)]
    judged = [i for i, c in enumerate(control) if not c]
    scores = dict(zip(judged, score([todo[i] for i in judged], [guesses[i] for i in judged]))) if judged else {}
    with open(SHADOW, "a") as fh:
        for i, r in enumerate(todo):
            fh.write(json.dumps({"id": r["id"], "ts": r["ts"], "project": r["project"], "prev": r["prev"][-600:],
                                 "real": r["prompt"], "persona": guesses[i], "real_intent": real[i]["intent"],
                                 "persona_intent": mine[i]["intent"], "control": control[i], "claims_action": claims[i], "sensible": scores.get(i)},
                                ensure_ascii=False) + "\n")
    return len(todo)


def summary(rows=None):
    """Running scores over substantive prompts: all time and the last 50."""
    rows = [s for s in (rows if rows is not None else shadowed()) if not s["control"]]

    def stats(sub):
        scored = [s["sensible"] for s in sub if s["sensible"]]
        return {"n": len(sub),
                "intent_match": round(sum(s["real_intent"] == s["persona_intent"] for s in sub) / len(sub), 3) if sub else None,
                "sensible_1_5": round(sum(scored) / len(scored), 2) if scored else None,
                "sensible_4_plus": round(sum(x >= 4 for x in scored) / len(scored), 3) if scored else None,
                "claims_action": sum(bool(s.get("claims_action")) for s in sub)}
    return {"all": stats(rows), "last_50": stats(rows[-50:])}


if __name__ == "__main__":
    with open(os.path.join(DATA, "shadow.lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("another shadow run is in progress")
        n = run()
        print(json.dumps({"new": n, **summary()}))
