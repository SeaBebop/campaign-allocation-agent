"""Evidence retrieval: load the supplied SQLite tables and build one cutoff-respecting
evidence bundle per marketing request.

Rule of the whole module: nothing reported after the request's `as_of` date is ever
returned. Rows that are visible but still waiting to settle are kept and marked pending.
"""
from __future__ import annotations

import csv
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "dataset"

TABLES = {
    "ads": "ads",
    "case_scopes": "case_scopes",
    "delivery_report": "delivery_report",
    "outcome_reports": "outcome_reports",
    "secondary_reports": "secondary_reports",
    "ab_tests": "ab_tests",
    "ad_limits": "ad_limits",
    "video_segment_metrics": "video_segment_metrics",
}


def _rows(db: Path, table: str) -> list[dict]:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f'SELECT * FROM "{table}"')]
    finally:
        con.close()


def read_requests(path: Path) -> list[dict]:
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


@dataclass
class Dataset:
    """All supplied tables, held in memory (they are small) with lookup indexes."""

    root: Path = DATASET
    t: dict[str, list[dict]] = field(default_factory=dict)

    def __post_init__(self):
        for name, table in TABLES.items():
            self.t[name] = _rows(self.root / f"{name}.sqlite", table)
        self.ads = {a["ad_id"]: a for a in self.t["ads"]}
        self.scopes = {s["scope_id"]: s for s in self.t["case_scopes"]}
        self.deliveries = {d["delivery_id"]: d for d in self.t["delivery_report"]}
        self.scopes_by_case: dict[str, list[dict]] = defaultdict(list)
        for s in self.t["case_scopes"]:
            if s["case_id"]:
                self.scopes_by_case[s["case_id"]].append(s)
        self.deliv_by_scope: dict[str, list[dict]] = defaultdict(list)
        for d in self.t["delivery_report"]:
            self.deliv_by_scope[d["scope_id"]].append(d)
        self.by_delivery: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
        for key in ("outcome_reports", "secondary_reports", "video_segment_metrics", "ab_tests"):
            for r in self.t[key]:
                self.by_delivery[r["delivery_id"]][key].append(r)
        self.limits_by_scope: dict[str, list[dict]] = defaultdict(list)
        for lim in self.t["ad_limits"]:
            self.limits_by_scope[lim["scope_id"]].append(lim)
        self.ab_by_id: dict[str, list[dict]] = defaultdict(list)
        for r in self.t["ab_tests"]:
            self.ab_by_id[r["comparison_id"]].append(r)
        self.briefs = self._load_briefs()

    def _load_briefs(self) -> dict[str, dict]:
        briefs = {}
        for p in sorted((self.root / "campaign_briefs").glob("*.md")):
            text = p.read_text(encoding="utf-8")
            m = re.search(r"campaign_\d+", text)
            if m:
                briefs[m.group(0)] = {"file": f"campaign_briefs/{p.name}", "text": text.strip()}
        return briefs

    # ------------------------------------------------------------------ bundle
    def bundle(self, req: dict) -> dict:
        """Everything the agent may use for one request, filtered to `as_of`."""
        case_id, as_of = req["case_id"], req["as_of"]
        scopes = sorted(self.scopes_by_case.get(case_id, []), key=lambda s: s["scope_id"])
        scope_ids = {s["scope_id"] for s in scopes}

        deliveries = [d for sid in sorted(scope_ids) for d in self.deliv_by_scope[sid]
                      if d["delivery_date"] <= as_of]
        # Deliveries the question names explicitly (peer references, audits).
        named = set(re.findall(r"delivery_\d+", req["question"]))
        extra = [self.deliveries[d] for d in sorted(named)
                 if d in self.deliveries and self.deliveries[d]["scope_id"] not in scope_ids
                 and self.deliveries[d]["delivery_date"] <= as_of]

        def visible(rows):
            return sorted([r for r in rows if r["reported_on"] <= as_of],
                          key=lambda r: (r.get("event") or r.get("metric") or "", r["reported_on"]))

        deliv_out = []
        for d in deliveries + extra:
            rec = dict(d)
            rec["in_case_scope"] = d["scope_id"] in scope_ids
            rec["outcome_reports"] = visible(self.by_delivery[d["delivery_id"]]["outcome_reports"])
            rec["secondary_reports"] = visible(self.by_delivery[d["delivery_id"]]["secondary_reports"])
            rec["video_segments"] = sorted(
                [r for r in self.by_delivery[d["delivery_id"]]["video_segment_metrics"] if r["reported_on"] <= as_of],
                key=lambda r: r["segment_start_ms"])
            deliv_out.append(rec)

        # Completed A/B comparisons touching these deliveries and published by the cutoff.
        dids = {d["delivery_id"] for d in deliv_out}
        comp_ids = sorted({r["comparison_id"] for d in dids for r in self.by_delivery[d]["ab_tests"]})
        comparisons = []
        for cid in comp_ids:
            arms = [r for r in self.ab_by_id[cid] if r["reported_on"] <= as_of]
            if arms:
                comparisons.append({"comparison_id": cid, "arms": sorted(arms, key=lambda r: (r["arm_id"], r["delivery_id"]))})
        # Arms may reference deliveries outside the case scopes; include them as evidence too.
        for c in comparisons:
            for arm in c["arms"]:
                if (arm["delivery_id"] not in dids and arm["delivery_id"] in self.deliveries
                        and self.deliveries[arm["delivery_id"]]["delivery_date"] <= as_of):
                    d = self.deliveries[arm["delivery_id"]]
                    rec = dict(d)
                    rec["in_case_scope"] = False
                    rec["outcome_reports"] = visible(self.by_delivery[d["delivery_id"]]["outcome_reports"])
                    rec["secondary_reports"] = visible(self.by_delivery[d["delivery_id"]]["secondary_reports"])
                    rec["video_segments"] = []
                    deliv_out.append(rec)
                    dids.add(d["delivery_id"])

        # Limits: only those published by the cutoff. Whether each is in force is flagged.
        limits = []
        for sid in sorted(scope_ids):
            for lim in self.limits_by_scope[sid]:
                if lim["reported_on"] <= as_of:
                    x = dict(lim)
                    x["in_force"] = lim["effective_on"] <= as_of
                    limits.append(x)
        limits.sort(key=lambda r: (r["scope_id"], r["ad_id"], r["effective_on"], r["reported_on"]))

        ad_ids = {d["ad_id"] for d in deliv_out} | {lim["ad_id"] for lim in limits}
        ad_ids |= {a for a in re.findall(r"ad_\d+", req["question"]) if a in self.ads}
        ads = [self.ads[a] for a in sorted(ad_ids, key=_natural) if a in self.ads]

        return {
            "request": req,
            "brief": self.briefs.get(req["campaign_id"]),
            "scopes": scopes,
            "deliveries": deliv_out,
            "limits": limits,
            "comparisons": comparisons,
            "ads": ads,
        }


def _natural(s: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s)]
