"""Judgment bench (spec §9.2): run a labelled snapshot set N times against the local router and a deterministic rule
baseline; report invalid rate, false sends, misses, accuracy, agreement across runs and latency p50/p95.

Labelled set: JSONL, one case per line (schema in ``docs/bench.md``)::

    {"id": "c01", "now": "<aware ISO>", "records": [<snapshot records>], "profile": [<facts>],
     "label": {"decision": "silent|offer|question", "item_ref": "<ref>" | ["<ref>", ...], "ideal_text": "..."}}

The real set lives in the Ruby workspace (``<data>/bench/labelled.jsonl`` or ``judge.json`` ``bench_path``), never
in the repo; the repo ships an invented 10-case example (``docs/bench-example.jsonl``). Each run goes through the
same path as a live tick: ``prompt.build`` -> ``judge.judge`` -> ``validate.validate``. An invalid or rejected
answer counts as "no send". Unavailable runs (busy/offline/timeout) are counted and excluded from the rates.
Reports hold metrics only — no record content and no model text.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import judge, prompt, validate, wake
from .rollup import _ratio, percentile
from .schedule import band_at

LABELS = ("silent", "offer", "question")
LANES = ("personal", "business", "work")
UNAVAILABLE = ("busy_timeout", "offline", "timeout", "http_error", "model_missing", "budget_exceeded", "error")
BASELINE_BUCKETS = ("leave_by", "event_60m", "bill_overdue", "bill_due_today", "task_overdue")
DEFAULT_SET = Path("bench") / "labelled.jsonl"


class BenchError(ValueError):
    pass


def default_set_path(data_dir: Path, jcfg: dict) -> Path:
    if jcfg.get("bench_path"):
        return Path(jcfg["bench_path"]).expanduser()
    return Path(data_dir) / DEFAULT_SET


def _case(doc, n: int) -> dict:
    def bad(why):
        raise BenchError(f"line {n}: {why}")
    if not isinstance(doc, dict):
        bad("not an object")
    if not isinstance(doc.get("id"), str) or not doc["id"]:
        bad("id must be a non-empty string")
    try:
        now = datetime.fromisoformat(str(doc.get("now")))
    except ValueError:
        bad("now must be ISO-8601")
    if now.tzinfo is None:
        bad("now must carry a UTC offset")
    recs = doc.get("records")
    if not isinstance(recs, list):
        bad("records must be a list")
    for r in recs:
        if not isinstance(r, dict) or r.get("lane") not in LANES or not isinstance(r.get("ref"), str) \
                or not isinstance(r.get("source"), str):
            bad("each record needs lane (personal|business|work), source and ref")
    profile = doc.get("profile", [])
    if not isinstance(profile, list) or not all(isinstance(f, dict) and isinstance(f.get("fact"), str) for f in profile):
        bad("profile must be a list of {fact, category, inferred}")
    label = doc.get("label")
    if not isinstance(label, dict) or label.get("decision") not in LABELS:
        bad("label.decision must be silent|offer|question")
    refs = label.get("item_ref")
    if refs is not None and not (isinstance(refs, str) or (isinstance(refs, list) and all(isinstance(x, str)
                                                                                        for x in refs))):
        bad("label.item_ref must be a ref or a list of refs")
    if label.get("ideal_text") is not None and not isinstance(label["ideal_text"], str):
        bad("label.ideal_text must be a string")
    return {**doc, "now": now, "profile": profile}


def load_cases(path: Path) -> list[dict]:
    cases, seen = [], set()
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("//"):
            continue
        try:
            doc = json.loads(line)
        except json.JSONDecodeError:
            raise BenchError(f"line {n}: not JSON") from None
        c = _case(doc, n)
        if c["id"] in seen:
            raise BenchError(f"line {n}: duplicate id")
        seen.add(c["id"])
        cases.append(c)
    return cases


def _label_refs(case) -> set:
    refs = case["label"].get("item_ref")
    return set([refs] if isinstance(refs, str) else refs or [])


def baseline(case) -> dict:
    """Deterministic trigger rule: offer on a leave-by, an event within the hour, a bill due/overdue or an overdue
    task (first by that priority, then ref); otherwise silent. Never asks questions."""
    ann = wake.annotate(case["records"], case["now"])
    for b in BASELINE_BUCKETS:
        hits = sorted(ref for ref, a in ann.items() if b in a["buckets"])
        if hits:
            return {"decision": "offer", "item_ref": hits[0]}
    return {"decision": "silent", "item_ref": None}


def _correct(case, decision: str, ref) -> bool:
    label = case["label"]
    if decision != label["decision"]:
        return False
    refs = _label_refs(case)
    return decision == "silent" or not refs or ref in refs


def _rates(case_runs) -> dict:
    """case_runs: [(case, decision, ref)] for available runs."""
    silent = [x for x in case_runs if x[0]["label"]["decision"] == "silent"]
    wanted = [x for x in case_runs if x[0]["label"]["decision"] != "silent"]
    return {"accuracy": _ratio(sum(_correct(c, d, r) for c, d, r in case_runs), len(case_runs)),
            "false_send_rate": _ratio(sum(d != "silent" for _, d, _ in silent), len(silent)),
            "miss_rate": _ratio(sum(d == "silent" for _, d, _ in wanted), len(wanted))}


def run_once(router, case, *, deadline_s: float, home_addresses=(), employee_names=()) -> dict:
    band = band_at(case["now"])
    p = prompt.build(case["records"], case["now"], band=band.name if band else None, facts=case["profile"])
    j = judge.judge(router, p, deadline_s)
    out = {"outcome": j.outcome, "latency_ms": j.result.latency_ms, "model": j.result.model, "decision": None,
           "item_ref": None, "invalid": False, "rejected": None}
    if j.outcome in UNAVAILABLE:
        return out
    if j.outcome == "invalid":
        out.update(decision="silent", invalid=True)
        return out
    out.update(decision=j.decision, item_ref=j.item_ref)
    if j.decision != "silent":
        v = validate.validate(j.text, kind=j.decision, item=p.refs[j.item_ref], records=case["records"],
                              home_addresses=home_addresses, employee_names=employee_names)
        if not v.ok:
            out.update(decision="silent", item_ref=None, rejected=v.rule)
    return out


def run(cases: list, router=None, runs: int = 5, *, deadline_s: float = 1500, home_addresses=(),
        employee_names=()) -> dict:
    base_runs = [(c, b["decision"], b["item_ref"]) for c in cases for b in [baseline(c)]]
    report = {"cases": len(cases), "label_counts": dict(Counter(c["label"]["decision"] for c in cases)),
              "baseline": _rates(base_runs), "model": None}
    if router is None:
        return report
    avail, lat, agree, unavailable, invalid, rejected, rules, models = [], [], [], 0, 0, 0, Counter(), Counter()
    for c in cases:
        outs = []
        for _ in range(runs):
            o = run_once(router, c, deadline_s=deadline_s, home_addresses=home_addresses,
                         employee_names=employee_names)
            if o["model"]:
                models[o["model"]] += 1
            if o["outcome"] in UNAVAILABLE:
                unavailable += 1
                continue
            if o["latency_ms"] is not None:
                lat.append(o["latency_ms"])
            invalid += o["invalid"]
            if o["rejected"]:
                rejected += 1
                rules[o["rejected"]] += 1
            outs.append((o["decision"], o["item_ref"]))
            avail.append((c, o["decision"], o["item_ref"]))
        if outs:
            agree.append(Counter(outs).most_common(1)[0][1] / len(outs))
    n = len(avail)
    report["model"] = {
        "runs": len(cases) * runs, "runs_per_case": runs, "unavailable": unavailable,
        "invalid_rate": _ratio(invalid, n), "validator_rejection_rate": _ratio(rejected, n),
        "validator_rejections_by_rule": dict(rules), **_rates(avail),
        "agreement": {"value": round(100.0 * sum(agree) / len(agree), 1) if agree else None, "n": len(agree)},
        "latency_ms_p50": percentile(lat, 50), "latency_ms_p95": percentile(lat, 95),
        "decisions": dict(Counter(d for _, d, _ in avail)), "models": dict(models),
        "sampler": getattr(router, "sampler", None), "prompt_version": prompt.PROMPT_VERSION,
        "rules_version": prompt.rules_version(),
    }
    return report


def default_deadline(jcfg: dict | None = None) -> float:
    return float((jcfg or judge.DEFAULTS)["deadlines_s"]["weekday"])
