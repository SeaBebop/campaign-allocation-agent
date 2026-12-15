"""Build evaluation/usage_report.md from the run's usage ledger (+ judge ledger).

    python code/evaluation/usage.py --usage code/runs/usage_scored_gpt-6.1-terra_medium.json \
        --judge code/evaluation/judge_usage_evaluation.json
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agent.llm import CACHED_READ, PRICES  # noqa: E402


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--usage", type=Path, required=True)
    p.add_argument("--judge", type=Path)
    p.add_argument("--out", type=Path, default=HERE / "usage_report.md")
    a = p.parse_args()
    u = json.loads(a.usage.read_text(encoding="utf-8"))
    calls = [dict(c, stage="agent") for c in u["calls"]]
    if a.judge and a.judge.exists():
        calls += [dict(c, stage="evaluator") for c in json.loads(a.judge.read_text(encoding="utf-8"))
                  if c["purpose"] == "judge"]
    n = u["requests"]

    def agg(rows):
        t = defaultdict(float)
        for r in rows:
            t["calls"] += 1
            for k in ("input_tokens", "cached_tokens", "output_tokens", "reasoning_tokens", "cost_usd"):
                t[k] += r[k]
        t["total_tokens"] = t["input_tokens"] + t["output_tokens"]
        return t

    groups = defaultdict(list)
    for c in calls:
        groups[(c["stage"], c["model"], c["purpose"])].append(c)
    L = ["# Token usage and cost report", "",
         f"Run: `{u['run']}`. This is the final full-dataset run that produced the submitted `output.csv`: "
         f"{n} requests, {u['written']} rows written, wall time {u['seconds']} s (replay time; see Notes).", "",
         "Provider: **OpenAI** (Responses API). Models and prices used for the estimate (USD per 1M tokens):", "",
         "| model | input | cached input | output |", "|---|---|---|---|"]
    for m in sorted({c["model"] for c in calls}):
        pin, pout = PRICES[m]
        L.append(f"| {m} | ${pin:.2f} | ${pin * CACHED_READ.get(m, 0.1):.3f} | ${pout:.2f} |")
    L += ["", "Reasoning tokens are billed as output tokens and are included in the output counts. "
              "Cost is estimated from token counts and the list prices above.", "",
          "## Per model and purpose", "",
          "| stage | model | purpose | calls | input tokens | of which cached | output tokens | of which reasoning | total tokens | est. cost USD |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for (stage, model, purpose), rows in sorted(groups.items()):
        t = agg(rows)
        L.append(f"| {stage} | {model} | {purpose} | {int(t['calls'])} | {int(t['input_tokens']):,} | {int(t['cached_tokens']):,} | "
                 f"{int(t['output_tokens']):,} | {int(t['reasoning_tokens']):,} | {int(t['total_tokens']):,} | {t['cost_usd']:.4f} |")
    for label, rows in (("Agent (produces output.csv)", [c for c in calls if c["stage"] == "agent"]),
                        ("Evaluator judge", [c for c in calls if c["stage"] == "evaluator"]),
                        ("Overall", calls)):
        if not rows:
            continue
        t = agg(rows)
        L += ["", f"## {label}", "",
              f"- Model calls: {int(t['calls'])}",
              f"- Input tokens: {int(t['input_tokens']):,} (cached: {int(t['cached_tokens']):,})",
              f"- Output tokens: {int(t['output_tokens']):,} (reasoning: {int(t['reasoning_tokens']):,})",
              f"- Total tokens: {int(t['total_tokens']):,}; average per request: {t['total_tokens'] / n:,.0f}",
              f"- Estimated cost: ${t['cost_usd']:.2f}; per request: ${t['cost_usd'] / n:.4f}"]
    replayed = [c for c in calls if c.get("from_cache")]
    live = [c for c in calls if not c.get("from_cache")]
    live_cost = sum(c["cost_usd"] for c in live)
    n_media = sum(1 for c in calls if c["purpose"] == "media_description")
    no_default = sorted(m for m in {c["model"] for c in calls} if m not in CACHED_READ)
    L += ["", "## Notes", "",
          f"- Live versus replayed: {len(live)} of {len(calls)} calls in this report were live API calls "
          f"(estimated ${live_cost:.4f}); {len(replayed)} were replayed from the local response cache "
          "(`code/.cache/llm`, keyed by request content, filled by earlier development runs). "
          "The token and cost figures above are therefore a replayed estimate of the original generation cost, "
          "not new spend on this run. The wall time in the header is the replay time; "
          "a live run of similar size is recorded in `runs/usage_scored_gpt-6.1-terra_medium.json` "
          "(547.9 s for 1047 calls).",
          "- Two different kinds of caching appear here. \"Cached\" / \"of which cached\" in the tables are OpenAI prompt-cache "
          "hit tokens recorded from the original API responses. \"Replayed from the local response cache\" refers to the "
          "whole-call replays described above.",
          f"- Media descriptions: this ledger contains {n_media} `media_description` (vision) calls. Media descriptions are read from the on-disk "
          f"cache (`code/.cache/media`) without an API call, so the vision calls that created those files, made in earlier runs "
          f"with `{u.get('media_model', 'the --media-model')}`, are not included in these figures.",
          "- Prices are fixed list-price assumptions hard-coded in `agent/llm.py` (`PRICES`, `CACHED_READ`), not read from an external source."
          + (f" For {', '.join(no_default)} the cached-input price comes from the default multiplier (0.1 x input) because the model has no explicit `CACHED_READ` entry." if no_default else ""),
          "- No API keys or credentials appear in this report."]
    a.out.write_text("\n".join(L) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {a.out}")


if __name__ == "__main__":
    main()
