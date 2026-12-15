# Token usage and cost report

Run: `scored_final`. This is the final full-dataset run that produced the submitted `output.csv`: 500 requests, 500 rows written, wall time 46.9 s (replay time; see Notes).

Provider: **OpenAI** (Responses API). Models and prices used for the estimate (USD per 1M tokens):

| model | input | cached input | output |
|---|---|---|---|
| gpt-6-luna | $0.10 | $0.010 | $0.50 |
| gpt-6.1-terra | $1.00 | $0.050 | $5.00 |

Reasoning tokens are billed as output tokens and are included in the output counts. Cost is estimated from token counts and the list prices above.

## Per model and purpose

| stage | model | purpose | calls | input tokens | of which cached | output tokens | of which reasoning | total tokens | est. cost USD |
|---|---|---|---|---|---|---|---|---|---|
| agent | gpt-6.1-terra | plan | 1063 | 7,069,320 | 5,271,588 | 759,825 | 160,617 | 7,829,145 | 5.8604 |
| agent | gpt-6.1-terra | repair | 3 | 20,650 | 20,227 | 4,724 | 796 | 25,374 | 0.0251 |
| evaluator | gpt-6-luna | judge | 500 | 2,109,408 | 0 | 172,483 | 118,913 | 2,281,891 | 0.2972 |

## Agent (produces output.csv)

- Model calls: 1066
- Input tokens: 7,089,970 (cached: 5,291,815)
- Output tokens: 764,549 (reasoning: 161,413)
- Total tokens: 7,854,519; average per request: 15,709
- Estimated cost: $5.89; per request: $0.0118

## Evaluator judge

- Model calls: 500
- Input tokens: 2,109,408 (cached: 0)
- Output tokens: 172,483 (reasoning: 118,913)
- Total tokens: 2,281,891; average per request: 4,564
- Estimated cost: $0.30; per request: $0.0006

## Overall

- Model calls: 1566
- Input tokens: 9,199,378 (cached: 5,291,815)
- Output tokens: 937,032 (reasoning: 280,326)
- Total tokens: 10,136,410; average per request: 20,273
- Estimated cost: $6.18; per request: $0.0124

## Notes

- Live versus replayed: 6 of 1566 calls in this report were live API calls (estimated $0.0272); 1560 were replayed from the local response cache (`code/.cache/llm`, keyed by request content, filled by earlier development runs). The token and cost figures above are therefore a replayed estimate of the original generation cost, not new spend on this run. The wall time in the header is the replay time; a live run of similar size is recorded in `runs/usage_scored_gpt-6.1-terra_medium.json` (547.9 s for 1047 calls).
- Two different kinds of caching appear here. "Cached" / "of which cached" in the tables are OpenAI prompt-cache hit tokens recorded from the original API responses. "Replayed from the local response cache" refers to the whole-call replays described above.
- Media descriptions: this ledger contains 0 `media_description` (vision) calls. Media descriptions are read from the on-disk cache (`code/.cache/media`) without an API call, so the vision calls that created those files, made in earlier runs with `gpt-6.1-terra`, are not included in these figures.
- Prices are fixed list-price assumptions hard-coded in `agent/llm.py` (`PRICES`, `CACHED_READ`), not read from an external source. For gpt-6-luna the cached-input price comes from the default multiplier (0.1 x input) because the model has no explicit `CACHED_READ` entry.
- No API keys or credentials appear in this report.
