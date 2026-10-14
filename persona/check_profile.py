"""Fail if a quoted example in profile.md is not verbatim from the train split (catches holdout leaks)."""
import json, os, re, sys

from persona import DATA, HERE


def norm(s):
    return re.sub(r"\s+", " ", s.lower().replace("’", "'").replace("“", '"').replace("”", '"'))


def main():
    rows = [json.loads(l) for l in open(os.path.join(DATA, "corpus.jsonl"))]
    train = [norm(r["prompt"]) for r in rows if r["split"] == "train"]
    holdout = [norm(r["prompt"]) for r in rows if r["split"] == "holdout"]
    bad = 0
    for line in open(os.path.join(HERE, "profile.md")):
        for q in re.findall(r'"([^"]{4,}?)"(?=[ ,.;:)?\n]|$)', line):
            parts = [norm(p.strip(" .")) for p in re.split(r"…|<pasted …>", q) if len(p.strip(" .")) > 3]
            if parts and not all(any(p in t for t in train) for p in parts):
                leak = all(any(p in t for t in holdout) for p in parts)
                print(("HOLDOUT LEAK" if leak else "not in train") + f": {q}")
                bad += 1
    print(f"{bad} bad quotes")
    sys.exit(bool(bad))


if __name__ == "__main__":
    main()
