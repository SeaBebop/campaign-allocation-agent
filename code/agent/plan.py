"""Planner agent: one tool-calling loop per marketing request.

The model reads an evidence pack (retrieved records + exact computed metrics + VLM
creative descriptions), may call tools (plan checker, net-value recomputation,
arithmetic, direct creative viewing), and returns a structured plan. Code then validates
the plan, repairs hard-rule violations once via the model, and assembles the CSV row.
"""
from __future__ import annotations

import ast
import json
import operator
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from . import media
from .metrics import caps, check_allocations, pair_metrics, r2

PROMPT = (Path(__file__).resolve().parents[1] / "prompts" / "plan.md").read_text(encoding="utf-8")
MAX_TURNS = 10


# ------------------------------------------------------------------ output schema
class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Allocation(_M):
    ad_id: str
    scope_id: str
    amount_usd: float


class CreativeRec(_M):
    ad_variant_id: str | None
    element: str
    proposed_change: str
    reference: str | None
    reason: str | None
    source_id: str | None


class Comparison(_M):
    status: Literal["analyzed", "proposed"]
    comparison_id: str | None
    arms: list[str]
    varied: list[str]
    held_fixed: list[str]
    finding: str | None
    decision_rule: str | None
    estimated_cost_usd: float | None
    available_for_test_usd: float | None
    fits_budget: bool | None
    fits_deadline: bool | None
    feasibility_note: str | None


class EvidenceRef(_M):
    source_id: str
    detail: str


class UnitValue(_M):
    ad_id: str
    value_usd: float


class MetricOverride(_M):
    ad_id: str
    scope_id: str
    which: Literal["primary", "secondary"]
    value: float | None
    status: Literal["partial_window", "projected"]  # report-backed figures come from code, never overrides
    basis: str


class QuestionAsk(_M):
    ask: str  # one explicit request in the question, in the client's words
    answered_in: Literal["allocations", "rationale", "creative_recommendations", "comparisons", "evidence_refs", "decision_metrics"]
    answer: str  # the short answer itself (figure, choice, order, test, timestamp...)


class Plan(_M):
    # First field on purpose: the model enumerates what was asked before it plans.
    question_asks: list[QuestionAsk]
    allocations: list[Allocation]
    unit_values: list[UnitValue]
    metric_overrides: list[MetricOverride]
    creative_recommendations: list[CreativeRec]
    comparisons: list[Comparison]
    evidence_refs: list[EvidenceRef]
    rationale: str


# ------------------------------------------------------------------ evidence pack
def _j(x) -> str:
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"))


def render_pack(ds, bundle: dict, media_desc: dict[str, dict], metrics: list[dict]) -> str:
    req = bundle["request"]
    L = ["# EVIDENCE PACK", "## REQUEST"]
    L += [f"{k}: {v}" for k, v in req.items() if v not in ("", None)]
    if bundle["brief"]:
        L += ["", f"## CAMPAIGN BRIEF ({bundle['brief']['file']})", bundle["brief"]["text"]]
    L += ["", "## CASE SCOPES (eligible=1 may be funded; max_spend_usd is shared by all ads in the scope; null = no stated cap)"]
    for s in bundle["scopes"]:
        L.append(_j({k: s[k] for k in s if k != "case_id"}))
    L += ["", "## ADS (copy, CTA, and a VLM description of the media; use view_creative to inspect directly)"]
    for a in bundle["ads"]:
        L.append(f"### {a['ad_id']} [{a['ad_source']}] {a['brand']}")
        L.append(f"copy: {a['ad_copy']!r}  | cta: {a['cta']!r}  | media: {a['media_path'].replace(chr(10), ' + ') or '(none, text only)'}")
        d = media_desc.get(a["media_path"])
        if d:
            L.append(f"media summary: {d['summary']}")
            for m in d["moments"]:
                L.append(f"  - {m['start']}{'–' + m['end'] if m['end'] else ''}: {m['shown']}"
                         + (f" | text: {m['on_screen_text']}" if m['on_screen_text'] else ""))
            extra = {k: d[k] for k in ("product_first_visible", "call_to_action_visible", "people", "text_languages") if d.get(k)}
            if extra:
                L.append(f"  facts: {_j(extra)}")
            for n in d["notable_details"]:
                L.append(f"  * {n}")
    L += ["", "## DELIVERIES (reports visible at the cutoff only; count/numerator null = pending until settles_on)"]
    for d in bundle["deliveries"]:
        sc = ds.scopes.get(d["scope_id"], {})
        dims = {k: sc.get(k) for k in ("country", "region", "audience", "platform", "channel", "os", "language", "age_band")}
        tag = "case scope" if d["in_case_scope"] else "OUTSIDE this case's scopes (reference only)"
        L.append(f"### {d['delivery_id']} ({tag}) ad={d['ad_id']} scope={d['scope_id']} date={d['delivery_date']} "
                 f"spend=${d['spend_usd']} impressions={d['impressions']} clicks={d['clicks']} "
                 f"interactions={d['interactions']} video_starts={d['video_starts']}")
        if not d["in_case_scope"]:
            L.append(f"  scope dims: {_j(dims)}")
        for r in d["outcome_reports"]:
            L.append(f"  - {r['report_id']} {r['stage']} {r['event']}={r['count']} reported {r['reported_on']}"
                     + (f" settles {r['settles_on']}" if r['settles_on'] else "")
                     + (f" | def: {r['measurement_definition']}" if r['measurement_definition'] else ""))
        for r in d["secondary_reports"]:
            L.append(f"  - {r['report_id']} {r['metric']}={r['numerator']}/{r['denominator']} window {r['window_days']}d "
                     f"reported {r['reported_on']}" + (f" settles {r['settles_on']}" if r['settles_on'] else ""))
        for r in d["video_segments"]:
            L.append(f"  - {r['segment_report_id']} segment {media.mmss(r['segment_start_ms']/1000)}–{media.mmss(r['segment_end_ms']/1000)} "
                     f"playbacks {r['playbacks_at_start']}->{r['playbacks_at_end']} cta_clicks={r['cta_clicks']} reported {r['reported_on']}")
    L += ["", "## AD LIMITS published by the cutoff (in_force=false: effective after the cutoff, not binding today)"]
    for lim in bundle["limits"] or []:
        L.append(_j({k: lim[k] for k in ("limit_id", "scope_id", "ad_id", "max_spend_usd", "remaining_capacity",
                                          "effective_on", "reported_on", "in_force", "reason")}))
    if not bundle["limits"]:
        L.append("(none)")
    L += ["", "## COMPLETED A/B COMPARISONS published by the cutoff"]
    for c in bundle["comparisons"]:
        L.append(f"### {c['comparison_id']}")
        for arm in c["arms"]:
            L.append(f"  - {arm['arm_id']} delivery={arm['delivery_id']} reported {arm['reported_on']}\n"
                     f"    assignment: {arm['assignment_method']}\n    changed: {arm['changed_element']}\n    held fixed: {arm['held_fixed']}")
    if not bundle["comparisons"]:
        L.append("(none)")
    L += ["", "## COMPUTED METRICS per (ad, scope), pooled over that ad's deliveries in the scope (exact; from the latest visible snapshot of each report)"]
    for m in metrics:
        L.append(_j({k: m[k] for k in ("ad_id", "scope_id", "delivery_ids", "spend_usd", "outcomes", "primary",
                                        "primary_settles_on", "unit_value_usd", "net_value_per_spend_dollar",
                                        "secondary", "secondary_settles_on")}))
    c = caps(bundle)
    L += ["", "## CAPS (default reading)", _j(c)]
    return "\n".join(L)


# ------------------------------------------------------------------ tools
TOOLS = [
    {"type": "function", "name": "check_plan", "strict": True,
     "description": "Check proposed allocations against eligibility, scope caps (shared per scope), in-force ad limits and the budget. Returns errors and the unallocated remainder.",
     "parameters": {"type": "object", "additionalProperties": False, "required": ["allocations"], "properties": {
         "allocations": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                     "required": ["ad_id", "scope_id", "amount_usd"],
                                                     "properties": {"ad_id": {"type": "string"}, "scope_id": {"type": "string"},
                                                                    "amount_usd": {"type": "number"}}}}}}},
    {"type": "function", "name": "net_value", "strict": True,
     "description": "Recompute net value (outcomes x unit value - spend) per (ad, scope) using explicit per-ad unit values, e.g. signed contribution terms from the question or limit text.",
     "parameters": {"type": "object", "additionalProperties": False, "required": ["unit_values"], "properties": {
         "unit_values": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                     "required": ["ad_id", "value_usd"],
                                                     "properties": {"ad_id": {"type": "string"}, "value_usd": {"type": "number"}}}}}}},
    {"type": "function", "name": "calc", "strict": True,
     "description": "Evaluate an arithmetic expression exactly (+ - * / ** parentheses, round(x, n), min, max, abs). Use for every derived figure.",
     "parameters": {"type": "object", "additionalProperties": False, "required": ["expression"],
                    "properties": {"expression": {"type": "string"}}}},
    {"type": "function", "name": "view_creative", "strict": True,
     "description": "Look at an ad's actual image(s) or timestamped video frames when the text description is not enough to judge a creative detail or requirement.",
     "parameters": {"type": "object", "additionalProperties": False, "required": ["ad_id"],
                    "properties": {"ad_id": {"type": "string"}}}},
]

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Pow: operator.pow, ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Mod: operator.mod}
_FUNCS = {"round": round, "min": min, "max": max, "abs": abs}


def safe_eval(expr: str):
    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _FUNCS:
            return _FUNCS[n.func.id](*[ev(a) for a in n.args])
        if isinstance(n, (ast.List, ast.Tuple)):
            return [ev(e) for e in n.elts]
        raise ValueError("unsupported expression")
    return ev(ast.parse(expr.replace(",", ", "), mode="eval"))


def run_tool(name: str, args: dict, ds, bundle: dict, trace: list) -> list | str:
    if name == "check_plan":
        res = check_allocations(bundle, args["allocations"])
        return _j(res)
    if name == "net_value":
        uv = {u["ad_id"]: u["value_usd"] for u in args["unit_values"]}
        rows = pair_metrics(bundle, uv)
        return _j([{k: m[k] for k in ("ad_id", "scope_id", "spend_usd", "outcomes", "unit_value_usd", "primary",
                                       "net_value_per_spend_dollar")} | {"meets_limit": m["secondary"]["meets_limit"]}
                   for m in rows])
    if name == "calc":
        try:
            return _j({"expression": args["expression"], "result": safe_eval(args["expression"])})
        except Exception as e:  # noqa: BLE001 - report to the model
            return _j({"error": str(e)})
    if name == "view_creative":
        ad = next((a for a in bundle["ads"] if a["ad_id"] == args["ad_id"]), None)
        if not ad or not ad["media_path"].strip():
            return _j({"error": "no media for this ad (text only or unknown id)"})
        parts, kinds = media.media_parts(ad["media_path"])
        return [{"type": "input_text", "text": f"Media for {ad['ad_id']}: {kinds}"}] + parts
    return _j({"error": f"unknown tool {name}"})


def _clean_item(item: dict) -> dict:
    """Make a stored output item acceptable as input on the next turn."""
    item = dict(item)
    if item.get("type") == "message":
        item["content"] = [{k: v for k, v in c.items() if k in ("type", "text", "annotations", "refusal")}
                           for c in item.get("content", [])]
    item.pop("parsed", None)
    item.pop("parsed_arguments", None)
    return item


# ------------------------------------------------------------------ agent loop
async def plan_case(llm, model: str, effort: str, ds, bundle: dict, media_desc: dict) -> dict:
    metrics = pair_metrics(bundle)
    pack = render_pack(ds, bundle, media_desc, metrics)
    trace = {"case_id": bundle["request"]["case_id"], "model": model, "effort": effort,
             "retrieved": _retrieval_summary(bundle), "steps": []}
    inputs = [{"role": "developer", "content": PROMPT}, {"role": "user", "content": pack}]
    plan = None
    for turn in range(MAX_TURNS):
        output, parsed, usage = await llm.call(
            purpose="plan", model=model, text_format=Plan, tools=TOOLS, input=inputs,
            reasoning={"effort": effort}, max_output_tokens=32000)
        calls = [o for o in output if o.get("type") == "function_call"]
        trace["steps"].append({"turn": turn, "usage": usage,
                               "tool_calls": [{"name": c["name"], "arguments": c["arguments"]} for c in calls]})
        if not calls:
            plan = parsed
            break
        inputs = inputs + [_clean_item(o) for o in output]
        for c in calls:
            try:
                args = json.loads(c["arguments"])
                result = run_tool(c["name"], args, ds, bundle, trace)
            except Exception as e:  # noqa: BLE001
                result = _j({"error": f"tool failed: {e}"})
            trace["steps"][-1].setdefault("tool_results", []).append(
                result if isinstance(result, str) else "[media parts]")
            inputs.append({"type": "function_call_output", "call_id": c["call_id"],
                           "output": result})
    if plan is None:
        raise RuntimeError("planner did not return a plan")

    # Validate hard rules; give the model one chance to repair.
    check = check_allocations(bundle, [a.model_dump() for a in plan.allocations])
    trace["first_check"] = check
    cmp_errs = comparison_errors(bundle, plan)
    if not check["ok"] or cmp_errs:
        inputs = inputs + [{"role": "user", "content":
                            "Your plan violates hard rules: " + _j(check["errors"] + cmp_errs) +
                            ". Return a corrected full plan. Fix only what is needed."}]
        _, parsed, usage = await llm.call(purpose="repair", model=model, text_format=Plan, tools=TOOLS,
                                          tool_choice="none", input=inputs, reasoning={"effort": effort},
                                          max_output_tokens=32000)
        trace["steps"].append({"turn": "repair", "usage": usage})
        if parsed is not None:
            plan = parsed
        check = check_allocations(bundle, [a.model_dump() for a in plan.allocations])
    if comparison_errors(bundle, plan):
        # Last resort: an "analyzed" entry must be a recorded comparison; drop any that are not.
        ids = {c["comparison_id"] for c in bundle["comparisons"]}
        trace["dropped_comparisons"] = [c.model_dump() for c in plan.comparisons
                                        if c.status == "analyzed" and c.comparison_id not in ids]
        plan = plan.model_copy(update={"comparisons": [c for c in plan.comparisons
                                                       if not (c.status == "analyzed" and c.comparison_id not in ids)]})
    fallback = False
    if not check["ok"]:
        plan = _clamp(bundle, plan)
        fallback = True
        check = check_allocations(bundle, [a.model_dump() for a in plan.allocations])
    trace["final_check"] = check
    trace["fallback_clamp"] = fallback
    trace["plan"] = plan.model_dump()
    return {"plan": plan, "metrics": metrics, "trace": trace}


def comparison_errors(bundle: dict, plan: Plan) -> list[str]:
    """'analyzed' is reserved for completed comparisons recorded in the evidence."""
    ids = {c["comparison_id"] for c in bundle["comparisons"]}
    return [f"comparison marked analyzed but {c.comparison_id!r} is not a recorded completed A/B comparison in the "
            f"evidence; benchmarks against peer or reference deliveries belong in the rationale and evidence_refs, "
            f"and a new test must be status 'proposed'"
            for c in plan.comparisons if c.status == "analyzed" and c.comparison_id not in ids]


def _clamp(bundle: dict, plan: Plan) -> Plan:
    """Deterministic last resort: drop invalid rows and trim amounts to caps and budget."""
    c = caps(bundle)
    known = {a["ad_id"] for a in bundle["ads"] if a["ad_source"] == "campaign"}
    left = c["budget"]
    used: dict[str, float] = {}
    keep = []
    for a in plan.allocations:
        s = c["scopes"].get(a.scope_id)
        if not s or not s["eligible"] or a.ad_id not in known or a.amount_usd <= 0:
            continue
        room = [left, a.amount_usd]
        if s["max_spend_usd"] is not None:
            room.append(s["max_spend_usd"] - used.get(a.scope_id, 0))
        lim = c["ad_limits"].get(f"{a.ad_id}|{a.scope_id}")
        if lim and lim["max_spend_usd"] is not None:
            room.append(lim["max_spend_usd"])
        amt = r2(min(room))
        if amt and amt > 0:
            keep.append(Allocation(ad_id=a.ad_id, scope_id=a.scope_id, amount_usd=amt))
            used[a.scope_id] = used.get(a.scope_id, 0) + amt
            left -= amt
    return plan.model_copy(update={"allocations": keep})


def _retrieval_summary(bundle: dict) -> dict:
    return {
        "brief": bundle["brief"]["file"] if bundle["brief"] else None,
        "scopes": [s["scope_id"] for s in bundle["scopes"]],
        "deliveries": [d["delivery_id"] for d in bundle["deliveries"]],
        "outcome_reports": [r["report_id"] for d in bundle["deliveries"] for r in d["outcome_reports"]],
        "secondary_reports": [r["report_id"] for d in bundle["deliveries"] for r in d["secondary_reports"]],
        "limits": [lim["limit_id"] for lim in bundle["limits"]],
        "comparisons": [c["comparison_id"] for c in bundle["comparisons"]],
        "video_segments": [r["segment_report_id"] for d in bundle["deliveries"] for r in d["video_segments"]],
        "ads": [a["ad_id"] for a in bundle["ads"]],
    }


# ------------------------------------------------------------------ CSV row
def apply_overrides(metrics: list[dict], overrides, req: dict) -> list[dict]:
    """Apply question-defined metric readings (e.g. a worst-case audit bound or a
    projection the request prescribes). meets_limit is always recomputed by code."""
    import copy
    out = copy.deepcopy(metrics)
    idx = {(m["ad_id"], m["scope_id"]): m for m in out}
    op, limit = req["secondary_operator"], float(req["secondary_limit_pct"])
    for o in overrides or []:
        o = o if isinstance(o, dict) else o.model_dump()
        m = idx.get((o["ad_id"], o["scope_id"]))
        if not m:
            continue
        tgt = m[o["which"]]
        tgt["value"] = r2(o["value"]) if o["value"] is not None else None
        tgt["status"] = o["status"]
        tgt["override_basis"] = o["basis"]
        if o["which"] == "secondary":
            v = tgt["value"]
            tgt["meets_limit"] = None if v is None or o["status"] in ("pending", "unavailable") else \
                (v <= limit if op == "<=" else v >= limit)
    return out


def _num(x):
    if x is None:
        return None
    x = float(x)
    return int(x) if x.is_integer() else round(x, 2)


def known_ids(bundle: dict) -> set[str]:
    r = _retrieval_summary(bundle)
    ids = {bundle["request"]["case_id"], *r["scopes"], *r["deliveries"], *r["outcome_reports"],
           *r["secondary_reports"], *r["limits"], *r["comparisons"], *r["video_segments"], *r["ads"]}
    for c in bundle["comparisons"]:
        ids |= {a["arm_id"] for a in c["arms"]}
    return ids


def to_row(bundle: dict, result: dict) -> dict:
    req = bundle["request"]
    plan: Plan = result["plan"]
    uv = {u.ad_id: u.value_usd for u in plan.unit_values}
    metrics = pair_metrics(bundle, uv) if (uv and req["objective"] == "net_value") else result["metrics"]
    budget = float(req["budget_usd"])
    allocs = [{"ad_variant_id": a.ad_id, "scope": {"scope_id": a.scope_id}, "allocation_usd": _num(a.amount_usd)}
              for a in plan.allocations]
    unalloc = _num(budget - sum(a.amount_usd for a in plan.allocations))

    metrics = apply_overrides(metrics, plan.metric_overrides, req)
    dm = []
    for m in metrics:
        p, s = m["primary"], m["secondary"]
        dm.append({"ad_variant_id": m["ad_id"], "scope": {"scope_id": m["scope_id"]},
                   "primary": {"name": p["name"], "value": p["value"], "unit": p["unit"], "status": p["status"]},
                   "secondary": {"name": s["name"], "value": s["value"], "unit": s["unit"], "status": s["status"],
                                 "operator": s["operator"], "limit": s["limit"], "meets_limit": s["meets_limit"]}})

    crs = []
    for c in plan.creative_recommendations:
        d = {"ad_variant_id": c.ad_variant_id, "element": c.element, "proposed_change": c.proposed_change}
        for k in ("reference", "reason", "source_id"):
            if getattr(c, k):
                d[k] = getattr(c, k)
        crs.append(d)

    cmps = []
    for c in plan.comparisons:
        d = {"status": c.status, "comparison_id": c.comparison_id, "arms": c.arms, "varied": c.varied,
             "held_fixed": c.held_fixed}
        if c.status == "analyzed" and c.finding:
            d["finding"] = c.finding
        if c.decision_rule:
            d["decision_rule"] = c.decision_rule
        if c.status == "proposed" and c.finding:
            d["finding"] = c.finding
        for k in ("estimated_cost_usd", "available_for_test_usd"):
            if getattr(c, k) is not None:
                d[k] = _num(getattr(c, k))
        if c.fits_budget is not None:
            d["fits_budget"] = c.fits_budget
        if c.fits_deadline is not None:
            d["fits_deadline"] = c.fits_deadline
        if c.feasibility_note:
            d["feasibility_note"] = c.feasibility_note
        cmps.append(d)

    # Evidence: the model's citations (only ids that exist in the pack), then the core
    # records behind every funded or reported metric that the model did not cite.
    ids = known_ids(bundle)
    refs, seen = [], set()
    for r in plan.evidence_refs:
        if r.source_id in ids and r.source_id not in seen:
            refs.append({"source_id": r.source_id, "detail": r.detail})
            seen.add(r.source_id)
    result["trace"]["dropped_refs"] = [r.source_id for r in plan.evidence_refs if r.source_id not in ids]
    core = [(req["case_id"], f"Request: {req['objective']} on {req['success_event']}, budget ${req['budget_usd']}, "
                             f"{req['secondary_metric']} {req['secondary_operator']} {req['secondary_limit_pct']}%, cutoff {req['as_of']}")]
    for a in plan.allocations:
        s = next(x for x in bundle["scopes"] if x["scope_id"] == a.scope_id)
        core.append((a.scope_id, f"Eligible {s['region'] or s['country']} scope; cap "
                                 f"{'$' + str(_num(s['max_spend_usd'])) if s['max_spend_usd'] is not None else 'not stated'}"))
    for m in metrics:
        for rid in m["outcome_report_ids"]:
            core.append((rid, f"{m['ad_id']} in {m['scope_id']}: qualifying outcome report "
                              f"({m['outcomes'] if m['outcomes'] is not None else 'pending'} outcomes on ${m['spend_usd']})"))
        for rid in m["secondary_report_ids"]:
            s = m["secondary"]
            core.append((rid, f"{m['ad_id']} in {m['scope_id']}: {s['name']} "
                              + (f"{s['numerator']}/{s['denominator']} = {s['value']}%" if s["value"] is not None else s["status"])))
    for sid, det in core:
        if sid not in seen:
            refs.append({"source_id": sid, "detail": det})
            seen.add(sid)

    return {
        "case_id": req["case_id"],
        "allocations_json": _j(allocs),
        "unallocated_budget_usd": unalloc,
        "decision_metrics_json": _j(dm),
        "creative_recommendations_json": _j(crs),
        "comparisons_json": _j(cmps),
        "evidence_refs_json": _j(refs),
        "rationale": plan.rationale.strip(),
    }
