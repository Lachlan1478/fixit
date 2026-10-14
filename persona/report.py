"""Write data/report.md: corpus counts, distributions and 40 random prompts for a hand check."""
import collections, json, os, random

DATA = os.path.join(os.path.dirname(__file__), "data")


def main():
    rows = [json.loads(l) for l in open(os.path.join(DATA, "corpus.jsonl"))]
    lens = sorted(len(r["prompt"]) for r in rows)
    out = [f"# Corpus report\n\n{len(rows)} turn pairs, {len({r['session'] for r in rows})} sessions\n"]
    for field in ("project", "split", "kind", "source"):
        out.append(f"\n## By {field}\n" + "".join(f"- {k}: {v}\n" for k, v in collections.Counter(r[field] for r in rows).most_common()))
    out.append("\n## By month\n" + "".join(f"- {k}: {v}\n" for k, v in sorted(collections.Counter((r["ts"] or "")[:7] for r in rows).items())))
    out.append("\n## Prompt length (chars)\n" + ", ".join(f"p{int(q*100)}={lens[int(len(lens)*q)]}" for q in (.1, .25, .5, .75, .9, .99)) + "\n")
    out.append(f"\nPairs with no previous assistant output: {sum(not r['prev'] for r in rows)}\n")
    out.append("\n## Most repeated prompts\n" + "".join(f"- {v}× `{k}`\n" for k, v in collections.Counter(r["prompt"].lower() for r in rows).most_common(20)))
    random.seed(42)
    out.append("\n## 40 random samples — mark any not typed by Gaz\n")
    for i, r in enumerate(random.sample(rows, 40), 1):
        out.append(f"{i}. [{r['project']}, {r['kind']}] {r['prompt'][:300].replace(chr(10), ' ')}\n")
    open(os.path.join(DATA, "report.md"), "w").write("".join(out))


if __name__ == "__main__":
    main()
