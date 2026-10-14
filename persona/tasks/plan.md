# Plan: an AI persona that prompts like Gaz

## Overview
Build a persona (a system prompt plus a small set of retrieved examples) that, given where a Claude session currently stands, writes the next prompt Gaz would type, and so can steer a coding session the way he does. "Replicate what I do" is measured, not eyeballed: on held-out turns, a judge must find the persona's next prompt closer to Gaz's real one than a generic baseline's.

## Data sources (found 2026-10-13)
- `claude-agent/logs/sessions.jsonl`: 515 Projects-tab runs, each with prompt and result. Keep `desktop-*` and `default` (~315). Drop `asx-*`, `smoke`, `queue`, `logcheck` and `reattach` (automation).
- `~/.claude/projects/*/*.jsonl`: 3,383 user messages. Keep `-Users-gazmart-code*` (~940). Drop `bridge-chat` and `/private/tmp*` (LLM pipeline prompts, not typed by a human).
- `events.*.jsonl` (~1.8 GB): full traces, used only to recover the assistant turn before a prompt when the session files lack it.

## Decisions
- **Unit of data is a turn pair:** (Claude's previous output, truncated, then Gaz's next prompt). Behaviour means reacting to output, so prompts on their own are not enough.
- **Persona = profile + few-shot retrieval:** a written profile (style, priorities, recurring corrections, workflow habits), plus the k most similar past turn pairs at inference. No fine-tuning: about 1k examples is too few, and a prompt is inspectable.
- **Split by time:** the last ~15% of sessions are held out, so the persona is never tested on conversations it learned from.
- **Data stays local:** `persona/data/` is gitignored, because the corpus contains personal details (names, finances, health).

## Task list

### Phase 1: Corpus
- [x] T1 Extract human turn pairs from both sources into `data/corpus.jsonl` (dedupe; drop slash-commands, image stubs and the system-reminder wrapper)
- [x] T2 Human-vs-automation filter, then a validation report: counts by project and month, a length histogram, and 40 random samples for a hand check
- [x] T3 Time-based train/holdout split

Done: 702 pairs, frozen at 2026-10-13 10:40 UTC (`CUTOFF` in `extract.py`). The holdout is the latest sessions, about 20% of pairs. Prompts over 1,000 characters are tagged `pasted`. Two later passes caught agent-server smoke tests the sample missed; the filter is `BOT` in `extract.py`.

**Checkpoint A (passed 2026-10-13):** Gaz skims the 40 samples (fewer than 2 non-human prompts allowed) and confirms nothing should be excluded for privacy.

### Phase 2: Behaviour analysis
- [x] T4 Quantitative profile: length, vocabulary, typos and abbreviations ("u", "w"), question vs command ratio, and the share of "continue", "commit", "restart" and "is this live" style follow-ups
- [x] T5 Qualitative clustering (an LLM labels each prompt with an intent such as new feature, correction, verify, ship, status or meta) to find his recurring moves and what triggers each
- [x] T6 Write `profile.md`: tone, priorities (e.g. "smallest code", "show me", commit-then-restart), standard corrections, and decision rules ("after a feature lands → asks if it is live / to commit + restart")

Done:
- `stats.py` writes `data/stats.json`.
- `label.py` writes `data/labels.json`, using 11 intents. A second pass on 118 prompts agreed 87% of the time.
- `profile.md` is written. `check_profile.py` checks that every quote is verbatim from the train split; it caught 3 holdout leaks.

**Checkpoint B:** Gaz reads `profile.md` and marks each claim right, wrong or missing. Every claim cites at least 2 corpus examples.

### Phase 3: Persona
- [x] T7 `persona.py`: build the system prompt from the profile, retrieve k similar train pairs (BM25), call Claude, return the next prompt
- [x] T8 Baselines: (a) a generic "you are a developer" prompt; (b) the profile without retrieval

### Phase 4: Evaluation
- [x] T9 Eval with `evaluate.py <run> dev|holdout`. Tune on dev only: the latest ~100 train pairs, held out of the retrieval pool. Score the 151-pair holdout once, at the end. Metrics:
  - intent-match accuracy against the T5 labels
  - length within 2× of the real prompt
  - a pairwise LLM judge ("which is closer to what Gaz actually wrote?", sides randomised)
  - a style classifier: can a judge tell persona prompts from real ones? Target below 65% accuracy
- [x] T10 Error analysis: the 20 worst misses feed one or two profile revisions, re-scored on dev. Stop when gains are under 3 pts.

Results, holdout (151 pairs, `data/eval_final_v3.json`); persona then generic:
- the judge picks the persona as closer to Gaz's real prompt: 86 to 37, with 28 ties (70%, p < 0.0001)
- the judge spots the real prompt: persona 50% (chance), generic 89%
- intent match: 36% vs 31%; length within 2×: 40% vs 35%

Dev iterations:
- v2 → v3: added "default to the shortest control message", got +6 pts intent and +13 pts length.
- Retrieval (BM25 few-shot) lost to the profile alone twice, so it was removed.
- v4 (a status-vs-continue rule) over-predicted status on dev and was reverted. Its holdout run is in `eval_final.json` for reference.

Known gaps:
- After Claude offers jargon-laden options, the persona says "yes" where Gaz asks what it means.
- Reactions to something he saw in the app can't be predicted from the transcript.

**Checkpoint C (done):** the persona beats both baselines on the judge win-rate with p < 0.05, and Gaz blind-rates 20 mixed real and persona prompts.

### Phase 5: Capability ladder
One level at a time. Each level runs the same loop: change on dev, offline gate, live trial, Gaz signs off, promote. A level must not lower any earlier level's score; `evaluate.py` on the frozen holdout is the regression suite. Scores per version go in `scoreboard.md`.

- [~] **L1 Confidence.** The persona returns `{message, confidence}` and can abstain. Also fix the jargon gap.
  - Gate: on the holdout, the high-confidence third reaches ≥70% intent match, with no drop in win-rate.
  - Attempt 1 (confidence asked in the same call, plus the jargon rule) was rejected. Calibration worked (20% → 24% → 55%), but every holdout score fell: win-rate 70% → 62%, judge spots real 50% → 58%. Not committed.
  - Attempt 2 is committed. It keeps the v3 generation and adds a separate confidence call. Nothing regressed: win-rate 68%, judge spots real 44%. Calibration rises 24% → 30% → 47%, so the gate is not met.
  - High-confidence "continue" is right 3/6 on the holdout and 4/6 on dev. Every miss was a cut-off where he asked "where are we at?" instead, which is harmless.
  - Lesson: the 70% bar on next-move intent is probably unreachable from the transcript alone. Gate each later level on precision for the specific move it automates, measured live in L2.
  - The jargon rule is untested on its own; retry it as a separate change.

- [ ] **L2 Shadow (live, read-only).** After each Projects-tab run, the persona predicts Gaz's next prompt and logs it beside what he really typed (`data/shadow.jsonl`, joined from `sessions.jsonl`). It needs no agent-server change, and it grows a fresh test set every day.
  - Gate: 2 weeks of data, and the confidence scores stay calibrated on live data.
- [ ] **L3 Suggest.** Ghost text in the Projects terminal input; Tab accepts, typing overrides. Acceptance rate is the truest metric there is.
  - Gate: ≥40% of suggestions accepted unedited for control moves (continue, status, try now).
- [ ] **L4 Autopilot: continue.** It sends `continue` itself when a run is cut off (session limit reset, timeout, API error). The only uncertainty is timing.
  - Gate: 20 autonomous sends Gaz would have made, 0 regrets in his review of the log, and a cap per session.
- [ ] **L5 Autopilot: status and verify.** When a job is queued or Claude says it is deployed, it asks "status update?", "is this live?" or "have u tested this?", and only then pings Gaz with the answer.
  - Gate: as L4, plus Gaz rates the pings useful.
- [ ] **L6 Approve.** It picks among Claude's options like Gaz would, but never anything that ships, deletes or spends. This needs a new eval: an option-choice set (Claude offers 1/2/3, which did Gaz pick).
  - Gate: matches his pick ≥70%, then a live trial with a 2-minute veto window.
- [ ] **L7 Refine and brief.** It proposes Gaz's next idea for a product (taste: minimal UX, drill-down, tables and charts, phone) and writes new-project briefs in his style.
  - Gate: Gaz blind-rates them against his own.

Never in scope: commit, push, deploy, restart, rm, money, or messages to other people.

## Risks
- **Automation leaking into the corpus** (high). Mitigation: the T2 source filter plus a hand check.
- **The persona copies surface style but not judgement** (medium). Mitigation: the intent-match metric and the T10 error loop.
- **The LLM judge prefers longer or fancier text** (medium). Mitigation: randomise sides, include a length-matched comparison, and Gaz's blind check.
- **Privacy** (medium). Mitigation: data is gitignored, and nothing is sent anywhere except the Claude API.

## Open questions
- Is the target "write prompts like me" (assumed), or also "make the decisions I'd make" inside the session?
- Exclude any projects or topics (e.g. personal or health chats)?
