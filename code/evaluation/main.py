"""Evaluator for the campaign-allocation agent.

Reviews every case from evidence retrieval to the final decision:
  * Evidence  - right brief and scopes retrieved, every citation exists in the case's
                cutoff-filtered evidence (nothing after as_of).
  * Reasoning - reported metrics recompute exactly from the cited report rows; analyzed
                comparisons use recorded ids; test cost/budget fields are consistent.
  * Decision  - allocations respect eligibility, shared scope caps, in-force ad limits and
                the budget; every funded (ad, scope) has a confirmed primary metric and a
                confirmed secondary metric that meets the limit; unallocated reconciles.
  * Judge     - optional LLM judge: does the plan answer the question, and are its claims
                supported by the evidence pack?
With --expected (the worked sample answers), also scores agreement with them.

    python code/evaluation/main.py --output output.csv --traces code/traces/scored_final --judge
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from pydantic import BaseModel, ConfigDict  # noqa: E402

from agent import media  # noqa: E402
from agent.data import DATASET, ROOT, Dataset, read_requests  # noqa: E402
from agent.llm import LLM, Ledger  # noqa: E402
from agent.metrics import check_allocations, pair_metrics  # noqa: E402
from agent.plan import known_ids, render_pack  # noqa: E402

HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
JUDGE_PROMPT = (HERE.parent / "prompts" / "judge.md").read_text(encoding="utf-8")


class Judgement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answers_question: bool
    decision_supported: bool
    unsupported_claims: list[str]
    score: int  # 1-5
    note: str


# ------------------------------------------------------------------ deterministic checks
def check_case(ds: Dataset, req: dict, row: dict, trace: dict | None) -> dict:
    errs, warns, info = [], [], []
    bundle = ds.bundle(req)
    # format
    parsed = {}
    for col in HEADER:
        if col.endswith("_json"):
            try:
                v = json.loads(row[col])
                if not isinstance(v, list) or not all(isinstance(x, dict) for x in v):
                    errs.append(f"format: {col} is not an array of objects")
                parsed[col] = v if isinstance(v, list) else []
            except Exception:  # noqa: BLE001
                errs.append(f"format: {col} is not valid JSON")
                parsed[col] = []
    # evidence retrieval
    if trace:
        r = trace.get("retrieved", {})
        want_scopes = sorted(s["scope_id"] for s in ds.scopes_by_case.get(req["case_id"], []))
        if sorted(r.get("scopes", [])) != want_scopes:
            errs.append("evidence: retrieved scopes differ from the case's scopes")
        if not r.get("brief"):
            warns.append("evidence: no campaign brief retrieved")
        # Independent leakage check against the raw tables (not the agent's bundle).
        retrieved_ids = [x for k in ("deliveries", "outcome_reports", "secondary_reports", "limits",
                                     "comparisons", "video_segments") for x in r.get(k, [])]
        late = [x for x in retrieved_ids if (DATES.get(x) or "") > req["as_of"]]
        if late:
            errs.append(f"evidence: {len(late)} retrieved records postdate as_of: {late[:5]}")
        if trace.get("dropped_refs"):
            warns.append(f"evidence: agent cited {len(trace['dropped_refs'])} id(s) not in the evidence (removed)")
        if trace.get("fallback_clamp"):
            warns.append("decision: deterministic clamp fallback was needed")
        info.append(f"tools used: {sorted({c['name'] for s in trace.get('steps', []) for c in s.get('tool_calls', [])})}")
    else:
        warns.append("trace missing")
    ids = known_ids(bundle)
    bad_refs = [x["source_id"] for x in parsed.get("evidence_refs_json", []) if x.get("source_id") not in ids]
    if bad_refs:
        errs.append(f"evidence: citations not in cutoff evidence: {bad_refs[:5]}")
    late_cites = [x["source_id"] for x in parsed.get("evidence_refs_json", []) if (DATES.get(x.get("source_id")) or "") > req["as_of"]]
    if late_cites:
        errs.append(f"evidence: cited records dated after as_of: {late_cites[:5]}")
    # decision
    allocs = [{"ad_id": a["ad_variant_id"], "scope_id": a["scope"]["scope_id"], "amount_usd": a["allocation_usd"]}
              for a in parsed.get("allocations_json", [])]
    chk = check_allocations(bundle, allocs)
    errs += [f"decision: {e}" for e in chk["errors"]]
    try:
        if abs(float(row["unallocated_budget_usd"]) - chk["unallocated_usd"]) > 0.01:
            errs.append(f"decision: unallocated {row['unallocated_budget_usd']} != budget - allocations {chk['unallocated_usd']}")
    except ValueError:
        errs.append("format: unallocated_budget_usd is not a number")
    uv = {}
    for u in (trace or {}).get("plan", {}).get("unit_values", []):
        uv[u["ad_id"]] = u["value_usd"]
    # Recompute from the report rows WITHOUT the agent's overrides; overrides are reviewed separately.
    overrides = (trace or {}).get("plan", {}).get("metric_overrides", [])
    ov_pairs = {(o["ad_id"], o["scope_id"]) for o in overrides}
    raw = {(m["ad_id"], m["scope_id"]): m for m in pair_metrics(bundle, uv or None)}
    if overrides:
        info.append(f"question-defined metric readings: {len(overrides)}")
        for o in overrides:
            if o.get("status") not in ("projected", "partial_window"):
                errs.append(f"reasoning: override {o['ad_id']}/{o['scope_id']} claims status {o.get('status')}")
    for a in allocs:
        key = (a["ad_id"], a["scope_id"])
        m = raw.get(key)
        ok_raw = bool(m) and m["primary"]["status"] == "confirmed" and m["secondary"]["meets_limit"] is True
        if ok_raw:
            continue
        if key in ov_pairs:
            warns.append(f"decision: {key[0]}/{key[1]} funded on a question-defined reading, not on settled reports "
                         f"(reports: primary {m['primary']['status'] if m else 'none'}, secondary "
                         f"{m['secondary']['status'] if m else 'none'})")
        elif not m:
            errs.append(f"decision: {key[0]}/{key[1]} funded without its own delivery evidence in that scope")
        else:
            errs.append(f"decision: {key[0]}/{key[1]} funded without a confirmed primary and passing confirmed secondary "
                        f"(primary {m['primary']['status']}, secondary {m['secondary']['status']} {m['secondary']['value']})")
    # reasoning: reported metrics must recompute from report rows unless flagged as question-defined
    mism = 0
    for d in parsed.get("decision_metrics_json", []):
        key = (d.get("ad_variant_id"), (d.get("scope") or {}).get("scope_id"))
        m = raw.get(key)
        if key in ov_pairs:
            if not any(d[w].get("status") in ("projected", "partial_window") for w in ("primary", "secondary")):
                mism += 1
            continue
        if not m or d["primary"].get("value") != m["primary"]["value"] or d["secondary"].get("value") != m["secondary"]["value"] \
                or d["secondary"].get("meets_limit") != m["secondary"]["meets_limit"]:
            mism += 1
    if mism:
        errs.append(f"reasoning: {mism} decision metric(s) do not recompute from the reports")
    comp_ids = {c["comparison_id"] for c in bundle["comparisons"]}
    for c in parsed.get("comparisons_json", []):
        if c.get("status") == "analyzed" and c.get("comparison_id") not in comp_ids:
            errs.append(f"reasoning: analyzed comparison {c.get('comparison_id')} not in evidence")
        if c.get("status") == "proposed":
            if not c.get("decision_rule"):
                warns.append("reasoning: proposed test has no decision rule")
            if c.get("available_for_test_usd") is not None and abs(c["available_for_test_usd"] - chk["unallocated_usd"]) > 0.01:
                warns.append(f"reasoning: available_for_test_usd {c['available_for_test_usd']} != unallocated {chk['unallocated_usd']}")
            if None not in (c.get("estimated_cost_usd"), c.get("available_for_test_usd"), c.get("fits_budget")):
                if (c["estimated_cost_usd"] <= c["available_for_test_usd"] + 1e-9) != c["fits_budget"]:
                    errs.append("reasoning: fits_budget contradicts estimated cost vs available")
    if bundle["comparisons"] and not any(c.get("status") == "analyzed" for c in parsed.get("comparisons_json", [])):
        warns.append("reasoning: completed comparison in evidence was not analyzed")
    if not row.get("rationale", "").strip():
        errs.append("format: empty rationale")
    # Completeness: every request the agent listed from the question must reach the named output field.
    asks = (trace or {}).get("plan", {}).get("question_asks", [])
    if trace and "plan" in trace:
        if not asks:
            warns.append("reasoning: agent listed no requests from the question")
        col = {"allocations": "allocations_json", "rationale": "rationale", "creative_recommendations": "creative_recommendations_json",
               "comparisons": "comparisons_json", "evidence_refs": "evidence_refs_json", "decision_metrics": "decision_metrics_json"}
        # An empty allocation list is a valid answer ("commit nothing"); other fields must carry content.
        empty = [x["ask"][:60] for x in asks if not x.get("answer", "").strip()
                 or (x.get("answered_in") != "allocations"
                     and row.get(col.get(x.get("answered_in"), "rationale"), "") in ("", "[]"))]
        if empty:
            warns.append(f"reasoning: {len(empty)} listed request(s) not delivered: {empty[:2]}")
        info.append(f"question requests answered: {len(asks) - len(empty)}/{len(asks)}")
    return {"errors": errs, "warnings": warns, "info": info, "allocated": chk["allocated_usd"]}


DATES: dict[str, str] = {}


def build_date_index(ds: Dataset) -> None:
    """When each record became visible, from the raw tables."""
    for d in ds.t["delivery_report"]:
        DATES[d["delivery_id"]] = d["delivery_date"]
    for key, idf in (("outcome_reports", "report_id"), ("secondary_reports", "report_id"),
                     ("ad_limits", "limit_id"), ("video_segment_metrics", "segment_report_id")):
        for r in ds.t[key]:
            DATES[r[idf]] = r["reported_on"]
    for r in ds.t["ab_tests"]:
        DATES[r["comparison_id"]] = min(DATES.get(r["comparison_id"], r["reported_on"]), r["reported_on"])


# ------------------------------------------------------------------ agreement with worked answers
def agreement(row: dict, exp: dict) -> dict:
    def pairs(r):
        return {(a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"]) for a in json.loads(r["allocations_json"])}
    gp, ep = pairs(row), pairs(exp)
    keys = set(gp) | set(ep)
    pick = 1.0 if not keys else len(set(gp) & set(ep)) / len(keys)
    amt = 1.0 if all(abs(gp.get(k, 0) - ep.get(k, 0)) <= 1 for k in keys) else 0.0
    unal = 1.0 if abs(float(row["unallocated_budget_usd"]) - float(exp["unallocated_budget_usd"])) <= 1 else 0.0

    def lim(r):
        return {(m["ad_variant_id"], (m.get("scope") or {}).get("scope_id")): (m.get("secondary") or {}).get("meets_limit")
                for m in json.loads(r["decision_metrics_json"])}
    gl, el = lim(row), lim(exp)
    lim_s = (sum(gl.get(k) == v for k, v in el.items()) / len(el)) if el else 1.0

    def comps(r):
        c = json.loads(r["comparisons_json"])
        return ({x.get("comparison_id") for x in c if x.get("status") == "analyzed"}, any(x.get("status") == "proposed" for x in c))
    (ga, gpz), (ea, epz) = comps(row), comps(exp)
    cmp_s = (1.0 if ga == ea else 0.0) * 0.5 + (1.0 if gpz == epz else 0.0) * 0.5

    gr = {x["source_id"] for x in json.loads(row["evidence_refs_json"])}
    er = {x["source_id"] for x in json.loads(exp["evidence_refs_json"])}
    ref_s = len(gr & er) / len(er) if er else 1.0
    score = 100 * (0.30 * pick + 0.10 * amt + 0.10 * unal + 0.15 * lim_s + 0.15 * cmp_s + 0.20 * ref_s)
    return {"score": round(score, 1), "pick": round(pick, 2), "amounts": amt, "unallocated": unal,
            "limit_flags": round(lim_s, 2), "comparisons": cmp_s, "ref_recall": round(ref_s, 2)}


# ------------------------------------------------------------------ judge
async def judge_all(ds, reqs, rows, model, cap):
    ledger = Ledger(cap)
    llm = LLM(ledger, concurrency=16)
    media_desc = await media.describe_all(llm, model, ds.t["ads"])

    async def one(req):
        b = ds.bundle(req)
        pack = render_pack(ds, b, media_desc, pair_metrics(b))
        row = rows[req["case_id"]]
        plan = {k: row[k] for k in HEADER}
        _, parsed, _ = await llm.call(purpose="judge", model=model, text_format=Judgement,
                                      reasoning={"effort": "low"}, max_output_tokens=8000,
                                      input=[{"role": "developer", "content": JUDGE_PROMPT},
                                             {"role": "user", "content": pack + "\n\n# PLAN UNDER REVIEW\n" + json.dumps(plan, ensure_ascii=False)}])
        return req["case_id"], parsed.model_dump() if parsed else None
    res = await asyncio.gather(*(one(r) for r in reqs if r["case_id"] in rows))
    return dict(res), ledger


# ------------------------------------------------------------------ report
def main():
    p = argparse.ArgumentParser()
    p.add_argument("--output", type=Path, default=ROOT / "output.csv")
    p.add_argument("--requests", type=Path, default=DATASET / "marketing_requests.csv")
    p.add_argument("--traces", type=Path, required=True)
    p.add_argument("--expected", type=Path, help="worked answers to score agreement against (sample run)")
    p.add_argument("--judge", action="store_true")
    # A different, weaker model than the agent's, so the judge does not share its blind spots.
    p.add_argument("--judge-model", default="gpt-6-luna")
    p.add_argument("--cap", type=float, default=6.0)
    p.add_argument("--report", type=Path, default=HERE / "evaluation.md")
    p.add_argument("--title", default="Evaluation of the scored run")
    a = p.parse_args()

    ds = Dataset()
    build_date_index(ds)
    reqs = read_requests(a.requests)
    with open(a.output, encoding="utf-8", newline="") as f:
        header = next(csv.reader(f))
    with open(a.output, encoding="utf-8", newline="") as f:
        rows = {r["case_id"]: r for r in csv.DictReader(f)}
    raw = a.output.read_bytes()
    file_checks = {
        "header matches contract": header == HEADER,
        "one row per request (no duplicates)": _row_count(a.output) == len(reqs) and set(rows) == {r["case_id"] for r in reqs},
        "UTF-8 decodes": _utf8(raw),
        "LF line endings (no CR)": b"\r" not in raw,
    }
    exp = {}
    if a.expected:
        with open(a.expected, encoding="utf-8", newline="") as f:
            exp = {r["case_id"]: r for r in csv.DictReader(f)}

    judgements, jled = ({}, None)
    if a.judge:
        judgements, jled = asyncio.run(judge_all(ds, reqs, rows, a.judge_model, a.cap))

    results = []
    for req in reqs:
        cid = req["case_id"]
        if cid not in rows:
            results.append({"case_id": cid, "verdict": "FAIL", "errors": ["missing output row"], "warnings": [], "info": []})
            continue
        tp = a.traces / f"{cid}.json"
        trace = json.loads(tp.read_text(encoding="utf-8")) if tp.exists() else None
        r = check_case(ds, req, rows[cid], trace)
        j = judgements.get(cid)
        if j:
            r["judge"] = j
            if not j["decision_supported"] or j["score"] <= 2:
                r["warnings"].append(f"judge: score {j['score']}, decision_supported={j['decision_supported']}")
        if cid in exp:
            r["agreement"] = agreement(rows[cid], exp[cid])
        r["verdict"] = "FAIL" if r["errors"] else ("WARN" if r["warnings"] else "PASS")
        r["case_id"] = cid
        r["question"] = req["question"]
        results.append(r)

    write_report(a, results, file_checks, jled, len(reqs))
    v = Counter(r["verdict"] for r in results)
    print(f"verdicts: {dict(v)}")
    if exp:
        sc = [r["agreement"]["score"] for r in results if "agreement" in r]
        print(f"sample agreement score: {sum(sc)/len(sc):.1f} over {len(sc)} cases")
        print(json.dumps({k: round(sum(r['agreement'][k] for r in results if 'agreement' in r) / len(sc), 3)
                          for k in ("pick", "amounts", "unallocated", "limit_flags", "comparisons", "ref_recall")}))
    if a.judge and judgements:
        js = [j["score"] for j in judgements.values() if j]
        print(f"judge mean score {sum(js)/len(js):.2f}; judge spend ${jled.spent_live():.2f}")
    print(f"file checks: {file_checks}")


def _row_count(path: Path) -> int:
    with open(path, encoding="utf-8", newline="") as f:
        return sum(1 for _ in csv.DictReader(f))


def _utf8(b: bytes) -> bool:
    try:
        b.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def write_report(a, results, file_checks, jled, n):
    v = Counter(r["verdict"] for r in results)
    L = [f"# {a.title}", "",
         f"Output: `{a.output.name}`; requests: {n}; traces: `{a.traces.as_posix().split('/code/')[-1]}`.", "",
         "## How each case is reviewed", "",
         "- **Evidence**: the retrieved scopes match the case. The campaign brief was loaded. No retrieved report postdates `as_of`. Every cited `source_id` exists in the case's cutoff-filtered evidence.",
         "- **Reasoning**: every reported primary and secondary metric recomputes exactly from the latest visible report rows. Analyzed comparisons use recorded comparison ids. Proposed tests carry a decision rule, and their cost, `available_for_test_usd` and `fits_budget` fields are consistent with the rollout.",
         "- **Decision**: allocations use eligible scopes and campaign ads, and respect shared scope caps, in-force ad limits and the budget. `unallocated_budget_usd` reconciles. Every funded (ad, scope) has a confirmed primary metric and a confirmed secondary metric that meets the limit.",
         "- **Judge** (when enabled): an LLM reviewer reads the same evidence pack and the plan. It flags unsupported claims and checks whether the specific question was answered (score 1 to 5).",
         "",
         "Verdict: **FAIL** = a hard error (format, budget, cap, eligibility, an unqualified funded option, or a metric or citation that does not trace). **WARN** = a soft issue for review. **PASS** = no issues.",
         "", "## Summary", "",
         f"- Verdicts: PASS {v.get('PASS', 0)}, WARN {v.get('WARN', 0)}, FAIL {v.get('FAIL', 0)}",
         *[f"- File check, {k}: {'yes' if ok else 'NO'}" for k, ok in file_checks.items()]]
    js = [r["judge"]["score"] for r in results if r.get("judge")]
    if js:
        L.append(f"- Judge mean score: {sum(js)/len(js):.2f} / 5 over {len(js)} cases; "
                 f"answers_question {sum(r['judge']['answers_question'] for r in results if r.get('judge'))}/{len(js)}")
    ag = [r["agreement"] for r in results if r.get("agreement")]
    if ag:
        L.append(f"- Agreement with worked answers: {sum(x['score'] for x in ag)/len(ag):.1f} / 100 "
                 f"(pick {sum(x['pick'] for x in ag)/len(ag):.2f}, amounts {sum(x['amounts'] for x in ag)/len(ag):.2f}, "
                 f"unallocated {sum(x['unallocated'] for x in ag)/len(ag):.2f}, ref recall {sum(x['ref_recall'] for x in ag)/len(ag):.2f})")
    issues = Counter(e.split(":")[0] + ": " + e.split(":", 1)[1].strip()[:60] for r in results for e in r["errors"] + r["warnings"])
    if issues:
        L += ["", "### Most common issues", ""] + [f"- {k} ({c})" for k, c in issues.most_common(12)]
    L += ["", "## Verdict per case", "", "| case_id | verdict | reasons and relevant steps |", "|---|---|---|"]
    for r in results:
        bits = r["errors"] + r["warnings"]
        if r.get("judge"):
            bits.append(f"judge {r['judge']['score']}/5: {r['judge']['note']}")
        if r.get("agreement"):
            bits.append(f"agreement {r['agreement']['score']}")
        bits += r.get("info", [])
        reason = "; ".join(bits) if bits else "all checks passed"
        L.append(f"| {r['case_id']} | {r['verdict']} | {reason.replace('|', '/').replace(chr(10), ' ')} |")
    a.report.parent.mkdir(parents=True, exist_ok=True)
    a.report.write_text("\n".join(L) + "\n", encoding="utf-8", newline="\n")
    if jled:
        (a.report.parent / f"judge_usage_{a.report.stem}.json").write_text(json.dumps(jled.rows, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
