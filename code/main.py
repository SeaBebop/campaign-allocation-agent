"""Campaign-allocation agent: generate output.csv for the marketing requests.

    python code/main.py                      # 500 scored requests -> ./output.csv
    python code/main.py --sample             # 37 sample requests -> code/runs/sample_output.csv
    python code/main.py --cases case_36,case_37 --out /tmp/x.csv

Requires OPENAI_API_KEY in the environment.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from agent import media  # noqa: E402
from agent.data import DATASET, ROOT, Dataset, read_requests  # noqa: E402
from agent.llm import LLM, Ledger, SpendCapExceeded  # noqa: E402
from agent.plan import plan_case, to_row  # noqa: E402

HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
DEFAULT_MODEL = "gpt-6.1-terra"


def parse_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sample", action="store_true", help="run the 37 sample requests instead of the scored ones")
    p.add_argument("--input", type=Path, help="requests CSV (overrides --sample)")
    p.add_argument("--cases", help="comma-separated case_ids to run (subset)")
    p.add_argument("--out", type=Path, help="output CSV path")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--effort", default="medium", choices=["none", "low", "medium", "high", "xhigh"])
    p.add_argument("--media-model", default=DEFAULT_MODEL)
    p.add_argument("--concurrency", type=int, default=16)
    p.add_argument("--cap", type=float, default=25.0, help="hard USD cap on new (uncached) API spend for this run")
    p.add_argument("--run-name", default=None)
    p.add_argument("--no-cache", action="store_true")
    return p.parse_args()


async def run(args) -> int:
    t0 = time.time()
    inp = args.input or (DATASET / ("sample_marketing_requests.csv" if args.sample else "marketing_requests.csv"))
    run_name = args.run_name or (("sample" if args.sample else "scored") + f"_{args.model}_{args.effort}")
    if args.out:
        out = args.out
    elif args.cases:  # never let a partial run overwrite the submission file
        out = HERE / "runs" / f"partial_{run_name}.csv"
    else:
        out = (HERE / "runs" / "sample_output.csv") if args.sample and not args.input else ROOT / "output.csv"
    trace_dir = HERE / "traces" / run_name
    trace_dir.mkdir(parents=True, exist_ok=True)

    reqs = read_requests(inp)
    if args.cases:
        want = set(args.cases.split(","))
        reqs = [r for r in reqs if r["case_id"] in want]
    ds = Dataset()
    ledger = Ledger(args.cap)
    llm = LLM(ledger, concurrency=args.concurrency, use_cache=not args.no_cache)

    print(f"[{run_name}] {len(reqs)} requests, model={args.model} effort={args.effort}", flush=True)
    media_desc = await media.describe_all(llm, args.media_model, ds.t["ads"])
    print(f"media descriptions ready: {len(media_desc)} assets (${ledger.spent_live():.2f} new spend)", flush=True)

    rows: dict[str, dict] = {}
    failures: dict[str, str] = {}
    done = 0

    async def one(req):
        nonlocal done
        bundle = ds.bundle(req)
        try:
            res = await plan_case(llm, args.model, args.effort, ds, bundle, media_desc)
            rows[req["case_id"]] = to_row(bundle, res)
            trace = res["trace"]
        except SpendCapExceeded:
            raise
        except Exception as e:  # noqa: BLE001 - one failed case must not stop the run
            failures[req["case_id"]] = f"{type(e).__name__}: {e}"
            trace = {"case_id": req["case_id"], "error": failures[req["case_id"]]}
        (trace_dir / f"{req['case_id']}.json").write_text(json.dumps(trace, ensure_ascii=False, indent=1), encoding="utf-8")
        done += 1
        if done % 10 == 0 or done == len(reqs):
            print(f"  {done}/{len(reqs)} cases, ${ledger.spent_live():.2f} new spend", flush=True)

    try:
        await asyncio.gather(*(one(r) for r in reqs))
    except SpendCapExceeded as e:
        print(f"STOPPED: {e}. Completed cases are cached; rerun to resume.", flush=True)

    # Write rows in request order. Cases that failed are reported and left out; rerun to fill them.
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=HEADER, lineterminator="\n")
        w.writeheader()
        for r in reqs:
            if r["case_id"] in rows:
                w.writerow(rows[r["case_id"]])
    usage = {"run": run_name, "model": args.model, "effort": args.effort, "media_model": args.media_model,
             "requests": len(reqs), "written": len(rows), "failures": failures,
             "seconds": round(time.time() - t0, 1), "calls": ledger.rows}
    (HERE / "runs").mkdir(exist_ok=True)
    (HERE / "runs" / f"usage_{run_name}.json").write_text(json.dumps(usage, indent=1), encoding="utf-8")
    print(f"wrote {len(rows)}/{len(reqs)} rows to {out}; failures={len(failures)}; "
          f"new spend ${ledger.spent_live():.2f}; {usage['seconds']}s", flush=True)
    for k, v in failures.items():
        print(f"  FAILED {k}: {v}")
    return 0 if not failures and len(rows) == len(reqs) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(run(parse_args())))
