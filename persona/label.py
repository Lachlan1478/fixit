"""Label each corpus prompt with an intent via `claude -p`, writing data/labels.json ({row id: label})."""
import json, os, sys
from concurrent.futures import ThreadPoolExecutor

from persona import ask, parse_array

DATA = os.path.join(os.path.dirname(__file__), "data")
BATCH = 40
INTENTS = {
    "continue": "keep going with the current plan (continue, go on, keep going)",
    "approve": "answers Claude's question or picks an option (yes, do 1 and 3, go ahead, please implement)",
    "status": "asks for progress (where are we at, status update?, how did it go)",
    "verify": "asks whether something works or is live, or to check, test or show it (is this live?, try now, did you test it)",
    "ship": "commit, push, deploy, restart, make a repo",
    "report_problem": "says something is broken or wrong (I can't see X, request timed out, why is there an image from china)",
    "refine": "changes or adds to the current feature (make it clearer, add images, less text)",
    "new_task": "starts a new feature, project or unrelated job",
    "question": "asks Claude to explain or for an opinion, with no change requested",
    "meta": "about Claude, models, skills, tools or the session itself",
    "chitchat": "greetings or one-word fillers that are not approval",
}
PROMPT = """Classify each user message sent to a coding assistant. The text before it is the assistant's previous reply (may be empty).
Intents:
{intents}
Return ONLY a JSON array, one object per item, in order: {{"id": <id>, "intent": "<intent>", "typo": <true if the message has a spelling mistake>}}

{items}"""


def label_batch(batch):
    items = "\n\n".join(f"### id {n}\nPREVIOUS (tail): {r['prev'][-300:]!r}\nMESSAGE: {r['prompt'][:600]!r}" for n, (_, r) in enumerate(batch))
    text = PROMPT.format(intents="\n".join(f"- {k}: {v}" for k, v in INTENTS.items()), items=items)
    result = parse_array(ask(text, model="haiku", caller="label"))
    return {batch[x["id"]][0]: {"intent": x["intent"], "typo": x["typo"]} for x in result}


def main(path=os.path.join(DATA, "labels.json"), sample=None):
    rows = [json.loads(l) for l in open(os.path.join(DATA, "corpus.jsonl"))]
    old = json.load(open(path)) if os.path.exists(path) and sample is None else {}
    todo = [(r["id"], r) for i, r in enumerate(rows) if r["id"] not in old and (sample is None or i in sample)]
    batches = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]
    labels = old
    with ThreadPoolExecutor(4) as pool:
        for result in pool.map(label_batch, batches):
            labels.update(result)
    json.dump(labels, open(path, "w"), indent=0)
    print(f"{len(labels)} labels ({len(todo)} new) -> {path}")


if __name__ == "__main__":
    if sys.argv[1:] == ["recheck"]:
        main(os.path.join(DATA, "labels_recheck.json"), sample=set(range(0, 720, 6)))
    else:
        main()
