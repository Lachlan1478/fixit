"""Write data/stats.json: measurable style features of Gaz's typed prompts."""
import collections, json, os, re

DATA = os.path.join(os.path.dirname(__file__), "data")
ABBREV = ["u", "ur", "w", "pls", "plz", "dont", "cant", "isnt", "lets", "im", "thats", "whats", "doesnt", "wont", "didnt"]


def features(prompts):
    n = len(prompts)
    words = [w for p in prompts for w in re.findall(r"[A-Za-z']+", p)]
    lower = collections.Counter(w.lower() for w in words)
    lens = sorted(len(p) for p in prompts)
    return {
        "n": n,
        "chars_p25_p50_p75_p90": [lens[int(n * q)] for q in (.25, .5, .75, .9)],
        "words_median": sorted(len(p.split()) for p in prompts)[n // 2],
        "starts_lowercase": round(sum(p[0].islower() for p in prompts) / n, 2),
        "ends_question": round(sum(p.rstrip().endswith("?") for p in prompts) / n, 2),
        "ends_period": round(sum(p.rstrip().endswith(".") for p in prompts) / n, 2),
        "has_please": round(sum("please" in p.lower() or "pls" in p.lower() for p in prompts) / n, 2),
        "has_thanks": round(sum(bool(re.search(r"\b(thanks|thank you|cheers|ty)\b", p, re.I)) for p in prompts) / n, 2),
        "starts_can_you": round(sum(bool(re.match(r"(can|could) (you|u)\b", p, re.I)) for p in prompts) / n, 2),
        "multi_line": round(sum("\n" in p for p in prompts) / n, 2),
        "abbreviations_per_100_words": {a: round(100 * lower[a] / len(words), 2) for a in ABBREV if lower[a]},
        "top_openers": collections.Counter(" ".join(p.lower().split()[:2]) for p in prompts).most_common(30),
    }


def main():
    rows = [json.loads(l) for l in open(os.path.join(DATA, "corpus.jsonl"))]
    typed = [r for r in rows if r["kind"] == "typed" and r["split"] == "train"]
    stats = features([r["prompt"] for r in typed])
    after_question = [r for r in typed if r["prev"].rstrip().endswith("?")]
    stats["after_claude_asks_question"] = {
        "n": len(after_question),
        "reply_under_20_chars": round(sum(len(r["prompt"]) < 20 for r in after_question) / max(len(after_question), 1), 2),
    }
    json.dump(stats, open(os.path.join(DATA, "stats.json"), "w"), indent=1)
    print(json.dumps(stats, indent=1))


if __name__ == "__main__":
    main()
