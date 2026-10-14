"""Score persona vs baselines; writes data/eval_<run>.json. Usage: evaluate.py <run> dev|holdout [limit]"""
import json, math, os, random, sys
from concurrent.futures import ThreadPoolExecutor

import ledger
from label import label_batch
from persona import DATA, ask, confidence, generate, parse_array, train_pairs

MODES = ["persona", "generic"]
DEV_PAIRS = 100
JUDGE_BATCH = 10
PAIRWISE = """For each item: the assistant's last message, what the user ACTUALLY typed next, and two guesses A and B.
Which guess is closer to the real message, first in intent (what it asks the assistant to do next), then in style (length, tone, wording)?
Return ONLY a JSON array: [{{"id": <id>, "closer": "A" | "B" | "tie"}}]

{items}"""
REAL_OR_FAKE = """For each item: an assistant's last message, then two candidate replies. One was typed by the human user, the other written by an AI imitating him.
Return ONLY a JSON array: [{{"id": <id>, "real": "A" | "B"}}]

{items}"""


def batched(fn, items, size=JUDGE_BATCH):
    chunks = [items[i:i + size] for i in range(0, len(items), size)]
    with ThreadPoolExecutor(4) as pool:
        return [x for chunk in pool.map(fn, chunks) for x in chunk]


def pairwise(rows, gen, a_mode, b_mode, rng):
    flips = [rng.random() < .5 for _ in rows]
    def judge(chunk):
        items = []
        for n, (i, flip) in enumerate(chunk):
            a, b = gen[a_mode][i], gen[b_mode][i]
            if flip:
                a, b = b, a
            items.append(f"### id {n}\nASSISTANT: {rows[i]['prev'][-600:]!r}\nREAL: {rows[i]['prompt'][:500]!r}\nA: {a!r}\nB: {b!r}")
        verdicts = {x["id"]: x["closer"] for x in parse_array(ask(PAIRWISE.format(items="\n\n".join(items)), caller="judge:pairwise"))}
        swap = {"A": "B", "B": "A", "tie": "tie"}
        return [swap[verdicts.get(n, "tie")] if flip else verdicts.get(n, "tie") for n, (_, flip) in enumerate(chunk)]
    return batched(judge, list(zip(range(len(rows)), flips)))


def real_or_fake(rows, fakes, rng):
    real_is_a = [rng.random() < .5 for _ in rows]
    def judge(chunk):
        items = [f"### id {n}\nASSISTANT: {rows[i]['prev'][-600:]!r}\nA: {(rows[i]['prompt'] if ra else fakes[i])[:500]!r}\nB: {(fakes[i] if ra else rows[i]['prompt'])[:500]!r}"
                 for n, (i, ra) in enumerate(chunk)]
        guesses = {x["id"]: x["real"] for x in parse_array(ask(REAL_OR_FAKE.format(items="\n\n".join(items)), caller="judge:real_or_fake"))}
        return [guesses.get(n) == ("A" if ra else "B") for n, (_, ra) in enumerate(chunk)]
    return batched(judge, list(zip(range(len(rows)), real_is_a)))


def sign_test_p(wins, losses):
    """Two-sided binomial p-value that wins and losses are equally likely."""
    n, k = wins + losses, max(wins, losses)
    return min(1.0, 2 * sum(math.comb(n, j) for j in range(k, n + 1)) / 2 ** n) if n else 1.0


def calibration(conf, hits):
    """Intent match per confidence third, lowest first: rising accuracy means the confidence can gate actions."""
    order = sorted(range(len(conf)), key=lambda i: conf[i])
    thirds = [order[i * len(order) // 3:(i + 1) * len(order) // 3] for i in range(3)]
    return [{"mean_confidence": round(sum(conf[i] for i in t) / len(t), 2), "intent_match": round(sum(hits[i] for i in t) / len(t), 3), "n": len(t)} for t in thirds]


def tested_version():
    """The persona commit being evaluated, and whether persona/ had uncommitted edits on top of it."""
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sha = ledger._git(repo, "log", "-1", "--format=%H", "--", "persona")[:10]
    return sha, bool(ledger._git(repo, "status", "--porcelain", "--", "persona"))


def split(name):
    """Return the eval rows: the holdout, or dev (the latest ~100 train pairs, used for tuning the profile)."""
    train = train_pairs()
    if name == "holdout":
        rows = [json.loads(l) for l in open(os.path.join(DATA, "corpus.jsonl"))]
        return [r for r in rows if r["split"] == "holdout" and r["kind"] == "typed"]
    dev_sessions = set()
    for r in reversed(train):
        if sum(x["session"] in dev_sessions for x in train) >= DEV_PAIRS:
            break
        dev_sessions.add(r["session"])
    return [r for r in train if r["session"] in dev_sessions]


def main(run, split_name, limit=None):
    rows = split(split_name)[:limit]
    gold = json.load(open(os.path.join(DATA, "labels.json")))
    rng = random.Random(0)
    chunks = [rows[i:i + 8] for i in range(0, len(rows), 8)]
    gen = {}
    for mode in MODES:
        with ThreadPoolExecutor(4) as pool:
            gen[mode] = [g for part in pool.map(lambda c: generate(c, mode), chunks) for g in part]
    with ThreadPoolExecutor(4) as pool:
        conf = [c for part in pool.map(lambda i: confidence(rows[i:i + 8], gen["persona"][i:i + 8]), range(0, len(rows), 8)) for c in part]
    report = {"run": run, "split": split_name, "n": len(rows), "modes": {}}
    for mode in MODES:
        fake = [dict(r, prompt=g) for r, g in zip(rows, gen[mode])]
        labels = {}
        for chunk in [list(enumerate(fake))[i:i + 40] for i in range(0, len(fake), 40)]:
            labels.update(label_batch(chunk))
        hits = [labels.get(i, {}).get("intent") == gold[r["id"]]["intent"] for i, r in enumerate(rows)]
        intent = sum(hits) / len(rows)
        if mode == "persona":
            report["calibration"] = calibration(conf, hits)
        length = sum(.5 <= (len(g) + 1) / (len(r["prompt"]) + 1) <= 2 for g, r in zip(gen[mode], rows)) / len(rows)
        detected = sum(real_or_fake(rows, gen[mode], rng)) / len(rows)
        report["modes"][mode] = {"intent_match": round(intent, 3), "length_within_2x": round(length, 3), "judge_spots_real": round(detected, 3)}
    for a, b in [("persona", "generic")]:
        v = pairwise(rows, gen, a, b, rng)
        w, l = v.count("A"), v.count("B")
        report[f"{a}_vs_{b}"] = {"wins": w, "losses": l, "ties": v.count("tie"), "win_rate_ex_ties": round(w / max(w + l, 1), 3), "p": round(sign_test_p(w, l), 4)}
    report["samples"] = [{"prev": r["prev"][-300:], "real": r["prompt"], "gold": gold[r["id"]]["intent"], "confidence": conf[i], **{m: gen[m][i] for m in MODES}} for i, r in enumerate(rows)]
    json.dump(report, open(os.path.join(DATA, f"eval_{run}.json"), "w"), indent=1, ensure_ascii=False)
    ledger.record_eval(*tested_version(), run, report)
    print(json.dumps({k: v for k, v in report.items() if k != "samples"}, indent=1))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else None)
