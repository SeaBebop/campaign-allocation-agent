# Campaign Allocation Agent

My solution to **HackerRank Orchestrate, December 2026: "Are the Campaigns Working?"**. About 66,000 people registered and about 4,580 submitted a finished solution. This one placed about **900th**, around the top 20% of finishers.

## The problem
Each request is a marketer asking: *"As of this date, where should my remaining budget go, and are my ads working?"* For each of 500 requests, the agent must:
- use **only evidence reported by the cutoff date**. Late reports, pending counts and limits that start later are deliberate traps in the data.
- meet the client's **primary metric** and **secondary limit**, within the shared scope caps and per-ad limits.
- check **creative requirements against the actual images and videos**.
- analyse completed A/B tests and propose new ones that fit the remaining **money and time**.
- **cite the records** behind every claim.

The output is one CSV row per request with JSON columns: allocations, metrics, creative recommendations, comparisons and evidence.

## The approach in one line
> **Code handles the facts, the model handles judgment, and an independent checker verifies both.**

```
request ─► retrieve evidence (cutoff-filtered) ─► exact metrics + caps ─► planner agent (LLM + tools) ─► validate (+1 repair) ─► CSV row + trace
                                                                              ▲
                                   vision descriptions of every image/video ──┘
```

1. **Retrieval and metrics are code.** Evidence is filtered by the cutoff date, and cost per outcome, net value, the secondary-limit check and the caps are computed exactly.
2. **The creatives are seen, not guessed.** A vision model describes each image and video once, using frames with timestamps.
3. **The decision is made by an agent.** An LLM (`gpt-6.1-terra`) plans with tools: `check_plan`, `calc`, `net_value` and `view_creative`.
4. **Hard rules are enforced.** If a plan breaks a rule, the model gets one repair turn, and a deterministic fallback is the last resort.
5. **An independent evaluator checks the result.** It recomputes everything from the raw tables. A separate, weaker model (`gpt-6-luna`) gives a second opinion, and the run is scored against 37 worked samples.

## Results (final run)
| Check | Result |
|---|---|
| Rows | 500 / 500 |
| Rule-based verdicts | PASS 482 · WARN 18 · FAIL 0 |
| Agreement with the 37 worked answers | 99.3 / 100 |
| Exact-metric reproduction | 270 / 270 metrics, 37 / 37 allocations |
| LLM judge (weaker model) | 4.61 / 5 |
| Cost | about $0.012 per request, about $6 for the full run |

## How it was built
Claude Code wrote most of the code. **I directed the engineering process**, setting goals, challenging results and approving trade-offs:
- requesting a full architecture draft before implementation, discussing its strengths, weaknesses and end-to-end data flow, then approving the design I judged the best fit.
- enforcing a $50 ceiling, a $15 approval checkpoint and SDK-only access to the API key.
- requiring **fresh, read-only Haiku audits**, blind to the coding agent's conclusions.
- commissioning triage of 27 judge flags: 22 were judge errors, not reasons to change the agent.

The audit found **8 issues**, including a circular evaluator. My insistence on independent verification exposed checks that merely confirmed the agent's assumptions.

### My decision-making
**[Decision record](code/DECISIONS.md)**: all 30 decisions, their evidence, ownership and revisions.

## Repository layout
```
code/
  main.py               entry point: run the agent -> output.csv
  agent/                retrieval, exact metrics, media pass, planner agent, LLM wrapper
  prompts/              planner, media and judge prompts
  evaluation/           evaluator, usage report, and the final run's reports
  tests/                unit tests for the deterministic layer
  README.md             technical details: setup, how it works, reproducibility
  DECISIONS.md          decision record (D1–D30), lessons, limitations
```

## Running it
The challenge dataset belongs to HackerRank and is **not included**. With the challenge's `dataset/` folder placed at the repository root:

```bash
python -m venv code/.venv
code/.venv/bin/pip install -r code/requirements.txt     # Windows: code\.venv\Scripts\pip
export OPENAI_API_KEY=...
python code/main.py --run-name scored_final               # -> output.csv
python code/evaluation/main.py --traces code/traces/scored_final --judge
```

See [code/README.md](code/README.md) for details.

## Known limitations
- Video audio isn't analysed. We checked that no record in the dataset depends on it rather than assuming so.
- Accuracy on the 500 scored requests is estimated, since there was no answer key.
- The net value formula is supported by only two worked examples.
