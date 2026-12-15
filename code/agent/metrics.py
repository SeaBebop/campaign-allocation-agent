"""Exact metric arithmetic over an evidence bundle.

The language model never does arithmetic on its own: it reads these tables (and can
recompute net value with explicit unit values through a tool), so every number in the
output can be traced to report rows.
"""
from __future__ import annotations

from collections import defaultdict


def r2(x):
    return None if x is None else round(float(x) + 0.0, 2)


def latest(rows: list[dict], key: str, value: str) -> dict | None:
    """Most recent visible snapshot for one event/metric (rows are already cutoff-filtered)."""
    cand = [r for r in rows if r.get(key) == value]
    return max(cand, key=lambda r: r["reported_on"]) if cand else None


def pair_metrics(bundle: dict, unit_values: dict[str, float] | None = None) -> list[dict]:
    """One row per (ad, scope) among the case's own deliveries."""
    req = bundle["request"]
    event, sec_metric = req["success_event"], req["secondary_metric"]
    op, limit = req["secondary_operator"], float(req["secondary_limit_pct"])
    objective = req["objective"]
    default_value = float(req["outcome_value_usd"]) if req.get("outcome_value_usd") else None
    incentive = float(req["incentive_cost_usd"]) if req.get("incentive_cost_usd") else 0.0
    unit_values = unit_values or {}

    groups: dict[tuple, list[dict]] = defaultdict(list)
    for d in bundle["deliveries"]:
        if d["in_case_scope"]:
            groups[(d["ad_id"], d["scope_id"])].append(d)

    out = []
    for (ad, scope), ds in sorted(groups.items()):
        spend = sum(d["spend_usd"] for d in ds)
        outs, o_status, o_refs, settles = 0, "confirmed", [], []
        for d in ds:
            row = latest(d["outcome_reports"], "event", event)
            if row is None:
                o_status = "unavailable"
                continue
            o_refs.append(row["report_id"])
            if row["count"] is None:
                o_status = "pending" if o_status != "unavailable" else o_status
                settles.append(row["settles_on"])
            else:
                outs += row["count"]
        num = den = 0
        s_status, s_refs, s_settles = "confirmed", [], []
        for d in ds:
            row = latest(d["secondary_reports"], "metric", sec_metric)
            if row is None:
                s_status = "unavailable"
                continue
            s_refs.append(row["report_id"])
            if row["numerator"] is None:
                s_status = "pending" if s_status != "unavailable" else s_status
                s_settles.append(row["settles_on"])
            else:
                num += row["numerator"]
                den += row["denominator"]
        rate = None
        if s_status == "confirmed":
            if den == 0:
                s_status = "unavailable"
            else:
                rate = r2(100.0 * num / den)
        meets = None
        if rate is not None:  # judge the exact ratio, not the rounded display value
            exact = 100.0 * num / den
            meets = exact <= limit + 1e-9 if op == "<=" else exact >= limit - 1e-9

        value = unit_values.get(ad, default_value)
        primary_name, unit, pval = objective, None, None
        if o_status == "confirmed":
            if objective == "cost_per_outcome":
                unit = "USD"
                pval = r2(spend / outs) if outs else None
                if not outs:
                    o_status = "unavailable"
            elif objective == "max_confirmed_outcomes":
                unit, pval = "outcomes", outs
            elif objective == "net_value":
                unit = "USD"
                pval = r2(outs * (value - incentive) - spend) if value is not None else None
                if value is None:
                    o_status = "unavailable"
        else:
            unit = "USD" if objective != "max_confirmed_outcomes" else "outcomes"

        out.append({
            "ad_id": ad, "scope_id": scope,
            "delivery_ids": [d["delivery_id"] for d in ds],
            "spend_usd": r2(spend), "outcomes": outs if o_status == "confirmed" else None,
            "primary": {"name": primary_name, "value": pval, "unit": unit, "status": o_status},
            "primary_settles_on": max(settles) if settles else None,
            "unit_value_usd": value if objective == "net_value" else None,
            "net_value_per_spend_dollar": r2(pval / spend) if objective == "net_value" and pval is not None and spend else None,
            "secondary": {"name": sec_metric, "value": rate, "unit": "percent", "status": s_status,
                          "operator": op, "limit": _num(limit), "meets_limit": meets,
                          "numerator": num if s_status == "confirmed" else None,
                          "denominator": den if s_status == "confirmed" else None},
            "secondary_settles_on": max(s_settles) if s_settles else None,
            "outcome_report_ids": o_refs, "secondary_report_ids": s_refs,
        })
    return out


def _num(x: float):
    return int(x) if float(x).is_integer() else x


def caps(bundle: dict) -> dict:
    """Spending room per scope and per (ad, scope), as stated in the records.

    Scope caps are shared by all ads in the scope. Ad limits in force at the cutoff are
    listed; when several apply to one (ad, scope), the most recently effective one is the
    default reading, but the agent sees every limit and its reason text.
    """
    budget = float(bundle["request"]["budget_usd"])
    scope_caps = {}
    for s in bundle["scopes"]:
        cap = s["max_spend_usd"]
        scope_caps[s["scope_id"]] = {
            "eligible": bool(s["eligible"]),
            "max_spend_usd": cap,  # None = no stated scope cap (budget still binds)
        }
    ad_caps = {}
    for lim in bundle["limits"]:
        if not lim["in_force"]:
            continue
        key = (lim["ad_id"], lim["scope_id"])
        cur = ad_caps.get(key)
        if cur is None or (lim["effective_on"], lim["reported_on"]) >= (cur["effective_on"], cur["reported_on"]):
            ad_caps[key] = lim
    return {"budget": budget, "scopes": scope_caps,
            "ad_limits": {f"{a}|{s}": {"limit_id": v["limit_id"], "max_spend_usd": v["max_spend_usd"],
                                       "remaining_capacity": v["remaining_capacity"]}
                          for (a, s), v in ad_caps.items()}}


def check_allocations(bundle: dict, allocations: list[dict]) -> dict:
    """Hard-rule check used both as an agent tool and by the validator/evaluator."""
    c = caps(bundle)
    errs, warns = [], []
    known_ads = {a["ad_id"] for a in bundle["ads"] if a["ad_source"] == "campaign"}
    per_scope: dict[str, float] = defaultdict(float)
    seen = set()
    total = 0.0
    for a in allocations:
        ad, sc, amt = a.get("ad_id"), a.get("scope_id"), a.get("amount_usd")
        if amt is None or amt <= 0:
            errs.append(f"{ad}/{sc}: amount must be positive")
            continue
        if (ad, sc) in seen:
            errs.append(f"{ad}/{sc}: duplicate allocation row")
        seen.add((ad, sc))
        total += amt
        per_scope[sc] += amt
        if sc not in c["scopes"]:
            errs.append(f"{sc}: not one of this case's scopes")
            continue
        if not c["scopes"][sc]["eligible"]:
            errs.append(f"{sc}: scope is not eligible")
        if ad not in known_ads:
            errs.append(f"{ad}: not a campaign ad in this case's evidence")
        lim = c["ad_limits"].get(f"{ad}|{sc}")
        if lim and lim["max_spend_usd"] is not None and amt > lim["max_spend_usd"] + 1e-9:
            errs.append(f"{ad}/{sc}: {amt} exceeds ad limit {lim['limit_id']} of {lim['max_spend_usd']}")
    for sc, amt in per_scope.items():
        cap = c["scopes"].get(sc, {}).get("max_spend_usd")
        if cap is not None and amt > cap + 1e-9:
            errs.append(f"{sc}: total {amt} exceeds scope cap {cap}")
    if total > c["budget"] + 1e-9:
        errs.append(f"total {total} exceeds budget {c['budget']}")
    return {"ok": not errs, "errors": errs, "warnings": warns,
            "allocated_usd": r2(total), "unallocated_usd": r2(c["budget"] - total)}
