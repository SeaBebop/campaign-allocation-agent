# Campaign allocation agent: "Are the Campaigns Working?"

For each marketing request, this agent decides which ads to fund, in which eligible scopes, and with how much budget. It explains the decision against the client's primary metric and secondary limit. It also analyzes completed A/B comparisons, proposes tests, and recommends creative edits based on what the ads actually show.

## Setup

Requires Python 3.11+ and an OpenAI API key in the environment. The code never reads or prints the key; the SDK picks it up from `OPENAI_API_KEY`.

```bash
python -m venv code/.venv
code/.venv/bin/pip install -r code/requirements.txt          # Windows: code\.venv\Scripts\pip
export OPENAI_API_KEY=...                                     # PowerShell: $env:OPENAI_API_KEY="..."
```

`imageio-ffmpeg` ships its own ffmpeg binary, so no system install is needed. The supplied `dataset/` folder must sit next to `code/`, as in the challenge repository.

**Dataset not included.** The challenge dataset belongs to HackerRank and is not redistributed here. To run this, put the challenge's `dataset/` folder at the repository root, next to `code/`.

## Reproduce the submission

Run from the repository root:

```bash
python code/main.py --run-name scored_final          # 500 scored requests -> ./output.csv
python code/evaluation/main.py --traces code/traces/scored_final --judge
python code/evaluation/usage.py --usage code/runs/usage_scored_final.json \
       --judge code/evaluation/judge_usage_evaluation.json
```

These write `output.csv`, `code/evaluation/evaluation.md`, `code/evaluation/usage_report.md`, and one trace per case in `code/traces/<run>/`.

Development loops:

```bash
python code/main.py --sample                          # 37 samples -> code/runs/sample_output.csv
python code/evaluation/main.py --output code/runs/sample_output.csv \
       --requests dataset/sample_marketing_requests.csv --traces code/traces/sample_gpt-6.1-terra_medium \
       --expected dataset/sample_output.csv --report code/runs/eval_sample.md
python -m unittest discover -s code/tests             # deterministic layer, no API calls
```

Options: `--cases case_1,case_2`, `--model`, `--effort`, `--concurrency`, `--cap` (a hard USD cap on new API spend; the run stops cleanly and resumes from cache).

## How it works

```
request ─► retrieve (cutoff-filtered evidence) ─► exact metrics + caps ─► planner agent (LLM + tools) ─► validate (+1 repair) ─► CSV row + trace
                         ▲                                                    │
       VLM creative descriptions (once per asset) ───────────────────────────┘
```

1. **Evidence retrieval** (`agent/data.py`) collects the case's scopes, their deliveries, the outcome and secondary reports, video-segment metrics, ad limits, completed A/B comparisons, the ads (campaign and peer), the campaign brief, and any delivery the question names. **Nothing reported after `as_of` is returned.** Rows that are visible but unsettled stay in and are marked pending. Limits published but effective after the cutoff are flagged `in_force=false`.
2. **Exact metrics** (`agent/metrics.py`) take, for each delivery, the latest visible snapshot of the success event and the secondary metric. They pool these per (ad, scope) and compute cost per outcome, outcome counts, or net value (outcomes × unit value − spend), plus the secondary rate and `meets_limit` for the request's operator. Caps hold the eligibility, the shared scope cap, and the in-force ad limits. These numbers reproduce all 270 decision metrics and all 37 allocations in the worked samples (see `tests/`).
3. **Multimodal creative inspection** (`agent/media.py`) describes every image and video once with a vision-language model. Videos are sampled into frames labelled with timestamps (2 fps for short clips, via ffmpeg). The description records scenes, exact on-screen text, when the product first appears, CTAs, languages and compliance-relevant details. The agent can also look at the actual frames through the `view_creative` tool.
4. **Planner agent** (`agent/plan.py`, `prompts/plan.md`). An LLM reads the evidence pack and makes the decision. It decides which candidates qualify, applies any rule the question states (minimum outcomes, worst-case bounds, projections, indivisible blocks, signed contribution terms, slot or creative requirements), orders bookings, and writes the creative recommendations, comparisons, citations and rationale. Its tools:
   - `check_plan`: eligibility, caps, limits and budget check;
   - `net_value`: recomputes net value with explicit unit values;
   - `calc`: exact arithmetic;
   - `view_creative`: direct look at the media.

   Output is a strict Pydantic schema (OpenAI structured outputs).
5. **Validation**: code re-checks the plan's hard rules. If anything fails, the model gets one repair turn with the exact violations. A deterministic clamp is the last resort and is flagged in the trace and the evaluation. `unallocated_budget_usd` and `decision_metrics_json` are computed by code, never typed by the model. Citations not present in the cutoff evidence are removed. The core report ids behind every metric are always cited.

### How comparison results are used
Completed A/B comparisons that touch the case's deliveries and were published by the cutoff go to the agent with their assignment method, changed element and held-fixed text. The agent reports each arm's result and credits a creative element only when the comparison isolated it. Example: CHAGEE's test changed both flavor and cup count, so cup count is not credited and a follow-up test is proposed. A proposed test states the arms, what varies, what is held fixed, and a decision rule on both metrics. When prices are given, it carries `estimated_cost_usd`, `available_for_test_usd` (the budget left after the rollout) and `fits_budget`. It carries `fits_deadline` only when a date for the result is given.

## Evaluator (`evaluation/main.py`)
Every scored case gets a verdict in `evaluation/evaluation.md`:
- **Evidence**: the retrieved scopes equal the case's scopes, the brief was loaded, no retrieved report postdates `as_of`, and every citation exists in the cutoff evidence.
- **Reasoning**: every reported metric recomputes from the report rows. Analyzed comparison ids exist. Test cost, budget-left and `fits_budget` fields agree.
- **Decision**: the plan respects eligibility, caps, in-force limits and the budget; unallocated reconciles; and every funded option has a confirmed primary metric and a passing confirmed secondary metric. Funding that rests on a question-defined reading (projected or partial-window) is flagged WARN for review.
- **LLM judge** (`--judge`): a separate model call reads the same evidence pack and the plan. It scores 1 to 5 whether the question was answered and the decision supported, and lists unsupported claims.
- **Sample agreement** (`--expected`): agreement with the 37 worked answers, covering the ad and scope picked, amounts, unallocated budget, limit flags, comparisons and citation recall.

## Model choice

Measured on our own cases:

| model (effort=medium) | sample agreement (37 worked answers) | judge score, 42 hard scored cases | cost per case |
|---|---|---|---|
| **gpt-6.1-terra** (used) | 99.6 / 100 | 4.76 / 5 | ~$0.012 |
| gpt-6.2-sol | 99.4 / 100 | 4.38 / 5 | ~$0.025 |

Terra matched Sol at half the price. These trial judge scores came from a Terra judge, which may slightly favour Terra, so the sample agreement against the human-written worked answers is the primary signal. The final evaluation uses a different, weaker judge (`gpt-6-luna`) to avoid self-preference.

## Reproducibility and nondeterminism
- GPT-6.x reasoning models reject `temperature` and `seed`, so a fresh run can differ in wording, and occasionally in a borderline decision.
- Every model response is cached on disk under `code/.cache/llm/`, keyed by the full request content, so re-running the same code and prompts replays identical outputs.
- Retrieval, metrics, caps, validation and the evaluator's checks are deterministic.
- The run that produced the submitted `output.csv` is documented in `evaluation/usage_report.md`.

## Known limitations
- **Video audio is not analyzed.** All 28 videos have an audio track, but the agent sees frames and burned-in captions only. We measured the impact first. A strict search of every scored and sample question, ad-limit reason, A/B changed/held-fixed text and ad copy found 7 sound-related mentions. None requires hearing anything:
  - `case_237` asks for a placement that works *without* sound, which is a visual check;
  - `ad-limit_855`–`860` define a "dialogue teaser slot" by a visible shot.

  Broader matches were product names ("Soundgear", "soundcore") or ad captions. No allocation depends on audio. The cost is that creative ideas cannot cite narration or music. Transcribing the 28 videos once (for example with an OpenAI transcription model) would close this gap.
- **Accuracy on the 500 scored requests is estimated, not measured.** There is no answer key. Evidence for accuracy: 99.3/100 agreement on the 37 worked samples, an independent audit of 42 scored cases, and the evaluator verdicts.
- **The LLM judge is a weaker model** (`gpt-6-luna`) by design. Its flags are warnings only, and hard failures come only from deterministic checks.

## Layout
```
main.py                 entry point (agent run -> output.csv, traces, usage ledger)
agent/data.py           evidence retrieval with the as_of cutoff
agent/metrics.py        exact metrics, caps, allocation checker
agent/media.py          VLM creative descriptions, ffmpeg frame sampling
agent/plan.py           planner agent, tools, validation/repair, CSV row assembly
agent/llm.py            OpenAI wrapper: cache, usage/cost ledger, spend cap, retries
prompts/                media.md, plan.md, judge.md
evaluation/main.py      evaluator -> evaluation.md
evaluation/usage.py     usage_report.md from the run ledger
tests/                  unit tests for the deterministic layer
traces/                 per-case agent traces (generated; not in this repository)
runs/usage_scored_final.json  usage/cost ledger of the scored run (input to usage.py)
DECISIONS.md            decision record: what was decided, why, and by whom
```
