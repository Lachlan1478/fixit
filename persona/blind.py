"""Make data/blind.md (20 situations, each with Gaz's real reply or the persona's) and score it. Usage: blind.py make <run> | score"""
import json, os, random, re, sys

from persona import DATA

N = 20


def make(run):
    samples = [s for s in json.load(open(os.path.join(DATA, f"eval_{run}.json")))["samples"] if s["prev"].strip()]
    rng = random.Random(1)
    picked = rng.sample(samples, N)
    key = [rng.random() < .5 for _ in picked]
    lines = ["# Real or persona?\n\nAfter each reply write R (you typed it) or P (persona), e.g. `answer: R`.\n"]
    for i, (s, real) in enumerate(zip(picked, key), 1):
        lines.append(f"\n## {i}\nClaude: …{s['prev'][-250:]}\n\n> {s['real'] if real else s['persona']}\n\nanswer: \n")
    open(os.path.join(DATA, "blind.md"), "w").write("".join(lines))
    json.dump(key, open(os.path.join(DATA, "blind_key.json"), "w"))
    print(f"wrote {os.path.join(DATA, 'blind.md')}")


def score():
    answers = re.findall(r"^answer:\s*([RP])", open(os.path.join(DATA, "blind.md")).read(), re.M | re.I)
    key = json.load(open(os.path.join(DATA, "blind_key.json")))
    right = sum((a.upper() == "R") == real for a, real in zip(answers, key))
    print(f"{right}/{len(answers)} correct; 50% means you cannot tell the persona from yourself")


if __name__ == "__main__":
    make(sys.argv[2]) if sys.argv[1] == "make" else score()
