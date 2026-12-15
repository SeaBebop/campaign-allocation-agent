# Decision record

This file explains how the solution came to look the way it does: every significant choice, the evidence behind it, and who made it. Decisions that were later replaced are kept and marked, not deleted. That way you can see how the design changed when the evidence did.

**How the project was run.** I (the project owner) directed an AI coding agent, Claude Code (Claude Opus), that wrote most of the code. I set the goals, constraints and checkpoints, approved each phase, and made the calls on cost and scope. Independent Claude Haiku sub-agents audited the work. At runtime the solution itself uses OpenAI models.

**Who column:**
- **owner**: decided or required by me;
- **agent**: proposed by the coding agent, usually after I asked a question;
- **audit**: a fix that came out of an independent review.

## Project timeline

| # | Phase | Outcome |
|---|---|---|
| 1 | Explore the problem and data | Found the data traps: report cutoff dates, pending counts, limits that start later |
| 2 | Architecture and planning | Plain Python, OpenAI structured outputs, code for maths, the LLM for judgment |
| 3 | Exact core: retrieval, metrics, caps, unit tests | Reproduced all 270 worked decision metrics and all 37 worked allocations |
| 4 | Model layer: media descriptions, planner agent, validation | The tool-calling planner with one repair turn |
| 5 | Evaluator and the scoreboard against worked samples | Rule-based checks, an LLM judge, sample agreement |
| 6 | Iteration on samples and a probe of 42 hard cases; model trial | Samples 99.6/100, probe judge 4.76/5; Terra chosen over Sol |
| 7 | Independent audit, triage, fixes, final 500-case run | 500/500 rows; PASS 482, WARN 18, FAIL 0; judge 4.61/5; samples 99.3/100 |
| 8 | Packaging | code archive, output file, development transcript |
| 9 | Submission and AI interview | Placed about 900th of about 4,580 finishers (about the top 20%) |

## Decisions

| ID | Decision | Why / evidence | Who | Status |
|---|---|---|---|---|
| D1 | Plain Python in a single process, with no agent framework (no LangChain or Agents SDK) | Each case's evidence is small (about 2–3k tokens); the simplest option for graders to reproduce | agent, owner agreed | active |
| D2 | OpenAI through the plain `openai` SDK (Responses API, structured outputs) | An available API key; structured outputs remove parsing errors | owner | active |
| D3 | Only three dependencies: `openai`, `imageio-ffmpeg`, `pydantic` | ffmpeg is bundled through pip, so nothing needs a system install | agent, owner approved | active |
| D4 | The API key is only ever read by the SDK from `OPENAI_API_KEY`, and never printed or logged | Security requirement | owner | active |
| D5 | $50 total spend cap; the code enforces a hard per-run cap | Cost control. The project spent about $19.50 in total, about $6 of it on the final run | owner | active |
| D6 | Work on a dedicated branch; logs, traces and generated artifacts kept out of version control | Challenge rules | owner | active |
| D7 | Code does all arithmetic (metrics, caps, unallocated budget); the LLM decides and explains | Exact, checkable numbers | agent | active |
| D8 | ~~One LLM call per case with the evidence pasted into the prompt~~ | Cheapest, but it can't inspect media or apply rules a question defines | agent | **replaced by D9** |
| D9 | A tool-calling planner agent, plus a vision pass over the creatives, plus an LLM judge | The challenge said purely deterministic or regex solutions score lower, and creative-compliance rules need the real media | agent, after the owner shared that requirement | active |
| D10 | Videos are sent as frames (2 fps for short clips) with mm:ss timestamps; each asset is described once and cached | The API takes images, not video. The timestamps matched the worked answers | agent | active |
| D11 | Cutoff rule: use only rows reported on or before `as_of`, take the latest snapshot per delivery, and treat a null count as pending even after its settle date | A data audit found 30 cases with this trap | agent, verified by a sub-agent | active |
| D12 | An ad limit applies only once in force (`effective_on` on or before `as_of`); the most recent limit in force governs; the model reads the limit's reason text | 142 cases have limits that start after the cutoff | agent | active |
| D13 | A rule stated in the question (worst-case bounds, projections, minimum outcomes, indivisible blocks) overrides the defaults. The model records it as a `metric_override`, and code recomputes `meets_limit` | Probe case_642 failed without this | agent | active |
| D14 | Descriptive wording ("the pickup ad") does not exclude other candidates | Sample case_04 regressed after D13, and this fixed it | agent | active |
| D15 | Net value = outcomes × (unit value − incentive) − spend | Matches the worked samples case_12 and case_27. *Only two worked examples, so this is a thin base* | agent | active |
| D16 | A proposed test's cost is compared with the budget left after the rollout, not placed inside a scope cap | The problem statement says so | agent | active |
| D17 | Model `gpt-6.1-terra`, reasoning effort medium | Trial: Terra 99.6 / 4.76 vs Sol 99.4 / 4.38, at half the cost | agent, using the owner's rule "cheap but not dumb" | active |
| D18 | The full 500-case run needs explicit approval | Cost checkpoint | owner | active |
| D19 | Keep this decision record | So the owner can follow what happens between agents | owner | active |
| D20 | An independent, weaker auditor (a fresh Claude Haiku sub-agent, read-only, not told the agent's conclusions) cross-examines the code and recomputes sampled cases from the raw data | Avoid an agent grading its own work. **It found 8 issues, including a circular evaluator (see below)** | owner | active |
| D21 | The evaluator's LLM judge is a different, weaker model (`gpt-6-luna`) | Removes self-preference. It is noisy, so its flags are only warnings | owner | active |
| D22 | Stop the full run at $15 and report the spend and projected cost before going further; $50 is the absolute ceiling | Cost checkpoint | owner | active (never hit) |
| D23 | Haiku triage of the 27 cases the judge flagged: 22 were judge errors, 2 were real agent errors, 3 were minor gaps | Separate real errors from judge noise before changing anything | owner | done |
| D24 | The judge prompt states the dataset's conventions: caps and limits apply to new money, and historical spend is never netted | 22 of the 27 flags came from the judge netting historical spend; the worked answers confirm the convention | audit | active |
| D25 | General planner rules: check creative requirements against the actual media; never fund a non-compliant creative; use peer results as benchmarks only when comparable; list only identical elements in `held_fixed`; state test-budget shortfalls | Fixes the real errors and gaps found in triage, written as general rules, not case-specific patches | agent | active |
| D26 | Rerun all 500 cases after the prompt changes | The output must come from one consistent run (about $5) | owner approved | done |
| D27 | Question checklist: the plan starts with `question_asks` (each explicit request, its answer, and where it appears in the output), and the evaluator checks each one was answered | About 20 judge notes found partly answered questions. The gain was modest: probe 4.17 → 4.40 | agent proposed, owner approved | active |
| D28 | An `analyzed` comparison must be a recorded, completed A/B test; otherwise the model gets one repair turn, and as a last resort the comparison is dropped and flagged | The final run had 3 FAILs where peer benchmarks were labelled analyzed. The repair turn fixed all 3; the other 497 cases replayed from cache for $0.03 | agent | active |
| D29 | No audio transcription; documented as a known limitation | All 28 videos have audio, but no decision depends on it. Every text column was scanned: the 7 sound-related mentions were all visual checks, and the broader matches were product names, audience labels, or "caption" meaning ad copy | owner | active |
| D30 | Submission archive layout: the contents of `code/`, the scored traces, and the usage ledger. Excludes the dataset, virtual environments, caches and dev runs | Challenge packaging rules | agent | done |

## Lessons worth knowing about

**The circular evaluator (found by D20).** The first evaluator shared the agent's assumptions, so it agreed with the agent by design. It went wrong in three ways:
1. It recomputed metrics *with the agent's own question-specific overrides applied*, so a wrong override would still pass.
   **Fix:** it now recomputes from raw data without overrides, and anything funded only because of an override is a WARN.
2. Its check for future data reused the agent's date filter, so a bug in that filter would hide itself.
   **Fix:** the evaluator builds its own date index from the raw tables.
3. Funding with no supporting evidence was only a WARN.
   **Fix:** it is now a FAIL.

**The fallback path (it never fired, but here is how it works).** When the plan breaks a hard rule, the model gets one repair turn with the exact violations. If the rule is still broken, a deterministic clamp drops invalid rows and trims each amount to the budget left, the room under the scope cap, and the ad limit. The result is re-checked and recorded, and the evaluator marks a clamped case WARN and anything still violating FAIL. The clamp has known gaps:
- it does not re-check whether a kept option still qualifies on the metrics;
- it does not respect indivisible blocks;
- it does not subtract an ad limit already used by earlier rows;
- the rationale text is not regenerated.

A better design would return the budget as unallocated with an explanation. It ran 0 times in the final run.

## Known limitations
- Video audio is not analysed (D29).
- Accuracy on the 500 scored requests is estimated, not graded: there was no answer key. The evidence is 99.3/100 agreement on the 37 worked samples, the independent audits, and 0 FAIL from the rule-based checks.
- The net value formula (D15) rests on two worked examples.
- The LLM judge is deliberately weak, so its output is a second opinion, not ground truth.
