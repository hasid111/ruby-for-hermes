"""Snapshot assembly (spec §4/§5): run the configured collectors with per-source timeouts, contain every
failure, order records stably and compute the normalized decision-field hash for the S4 wake gate.

- Calendar first-class: a calendar failure, timeout or truncated answer sets ``skip_tick`` (never judge on
  partial calendar data) and travel is not run on it.
- Independent sources run concurrently on daemon threads; a source that overruns its timeout is recorded
  as ``timeout`` and abandoned (each collector's own I/O is also bounded, so nothing runs for long).
- The hash covers only decision fields (no ``fetched_at``, no exact weather values, travel minutes and
  depart-by rounded to 5 min, mail received times excluded) and is independent of record order.
No model calls and no sends happen here.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from datetime import datetime, timezone

from . import planning_firewall as firewall
from .collectors import base, bills, calendar, conduit, kanban, mail, mail_imap, notes_apple, notes_obsidian, reminders, todoist, travel, weather
from .collectors import config as ccfg
from .collectors import http as chttp
from .collectors.almanac import make_runner

SCHEMA = "ruby-snapshot/v1"
INDEPENDENT = ("todoist", "reminders", "weather", "bills", "mail", "notes_obsidian", "notes_apple", "kanban")
SKIP_REASON = "calendar_partial"

DECISION_FIELDS = {
    "calendar": ("lane", "title", "start", "end", "all_day", "busy", "location"),
    "travel": ("lane", "event_ref", "minutes", "depart_by", "provider", "reason"),
    "todoist": ("lane", "title", "due", "overdue", "priority"),
    "reminders": ("lane", "title", "due", "overdue"),
    "weather": ("lane", "block_start", "precip_bucket", "temp_bucket", "alerts"),
    "bills": ("lane", "payee", "next_due", "amount", "status", "eligible", "needs_confirmation", "overdue"),
    # Bodies are deliberately not decision fields: the hash is keyed by message, not by its text.
    "mail": ("lane", "pointer_only", "subject", "subject_hash", "unread", "flagged", "needs_reply", "count",
             "subject_hashes"),
    # Notes: pointer + title hash + modification time; title text and body are never decision fields.
    "notes_obsidian": ("lane", "pointer_only", "title_hash", "modified"),
    "notes_apple": ("lane", "pointer_only", "title_hash", "modified"),
    "kanban": ("lane", "title", "status", "priority", "assignee", "project_id", "stale", "run_profile", "blocked"),
}
FAMILY = {"almanac_travel": "travel", "osrm_estimate": "travel"}
# provider-neutral task sources (``ruby.task_sources``): dynamic per-(alias, account) names, the same decision fields
# as todoist (provider alias, account digest, item id and contract tag are bookkeeping, not decisions)
TASK_SOURCE = re.compile(r"task_[0-9a-f]{16}", re.ASCII)
TASK_DECISION_FIELDS = ("lane", "title", "due", "overdue", "priority")
NON_DECISION = {"fetched_at"}
# Todoist reader -> the ref prefix its records carry. The snapshot's todoist coverage names the active one
# (``ref_prefix``), so an OK list, even an empty one, vouches only for that reader's refs: a reader switch leaves the
# other reader's task-linked state alone instead of reading it as completed.
TODOIST_REF_PREFIXES = ("todoist", "todoist_mcp")


def todoist_ref_prefix(cfg: dict) -> str:
    return "todoist_mcp" if ((cfg or {}).get("todoist") or {}).get("provider") == "hermes" else "todoist"


def ok_ref_prefixes(coverage) -> set:
    """Ref prefixes (text before the first ``:``) whose absence from this snapshot is evidence: one per source that
    reported OK, named as before by the source itself, except todoist, which vouches only for its ``ref_prefix``
    (``todoist`` = REST when unmarked; an unknown marker vouches for nothing)."""
    out = set()
    for c in coverage or []:
        if not isinstance(c, dict) or not c.get("ok"):
            continue
        if c.get("task_contract") is not None and c.get("complete") is not True:
            continue    # a provider-neutral task source vouches for its absences only when its answer was complete
        if c.get("source") == "todoist":
            prefix = c.get("ref_prefix", "todoist")
            if prefix in TODOIST_REF_PREFIXES:
                out.add(prefix)
        else:
            out.add(c.get("source"))
    return out


def _hosted(source, section, now):
    # Import at use time: ordinary installations need no connector runtime.
    base.admit(section)
    from .collectors import hosted_read
    if source == 'calendar':
        from .collectors import google_calendar as adapter
    elif source == 'mail':
        from .collectors import gmail as adapter
    elif source == 'todoist':
        from .collectors import connector_tasks as adapter
    else:
        return base.failed(source, 'unsupported_connector')
    return adapter.collect(section, now, read=hosted_read.read)


def hosted_calendar_fn(cfg):
    def fetch(now, days):
        timeout = cfg['timeouts_s']['calendar']
        section = _section(cfg, 'calendar', timeout)
        section['horizon_h'] = 24 * (days + 1)
        result = _Job('calendar', _hosted, ('calendar', section, now), timeout).start().result()
        return list(result.records) if result.coverage.get('ok') else None
    return fetch


def default_collectors(cfg: dict) -> dict:
    alm = cfg.get("almanac") or {}
    runner = make_runner(alm.get("app"), alm.get("bridge_dir"), json_dir=alm.get("json_dir"))
    http = chttp.get_json
    use_conduit = cfg.get("backend") == "conduit"
    conduit_sec = cfg.get("conduit") or {}
    use_imap = (cfg.get("mail") or {}).get("backend") == "imap"
    readers = {
        "calendar": (lambda sec, now: conduit.collect_calendar(conduit_sec, now)) if use_conduit
        else (lambda sec, now: calendar.collect(sec, now, almanac=runner)),
        "travel": lambda sec, now, events: travel.collect(sec, now, events, almanac=runner,
                                                          geocode=travel.Nominatim(http),
                                                          route=travel.make_osrm_route(http)),
        "todoist": lambda sec, now: todoist.collect(sec, now, http=http),
        "reminders": (lambda sec, now: conduit.collect_reminders(conduit_sec, now)) if use_conduit
        else (lambda sec, now: reminders.collect(sec, now, almanac=runner)),
        "weather": lambda sec, now: weather.collect(sec, now, http=http),
        "bills": lambda sec, now: bills.collect(sec, now),
        "mail": (lambda sec, now: mail_imap.collect(sec, now)) if use_imap
        else (lambda sec, now: mail.collect(sec, now)),
        "notes_obsidian": lambda sec, now: notes_obsidian.collect(sec, now),
        "notes_apple": lambda sec, now: notes_apple.collect(sec, now),
        "kanban": lambda sec, now: kanban.collect(sec, now),
    }

    for name in ('calendar', 'mail', 'todoist'):
        if (cfg.get(name) or {}).get('provider') == 'hermes':
            readers[name] = lambda sec, now, source=name: _hosted(source, sec, now)
    return readers


class _Job:
    def __init__(self, source: str, fn, args: tuple, timeout: float):
        self.source, self.timeout = source, timeout
        self.out: base.Result | None = None
        self.thread = threading.Thread(target=self._run, args=(fn, args), name=f"ruby-{source}", daemon=True)

    def _run(self, fn, args):
        self.out = base.guarded(self.source, lambda: fn(*args))

    def start(self) -> "_Job":
        self._t0 = time.monotonic()
        self.thread.start()
        return self

    def result(self) -> base.Result:
        self.thread.join(max(0.0, self.timeout - (time.monotonic() - self._t0)))
        if self.thread.is_alive() or self.out is None:
            return base.failed(self.source, "timeout")
        res = self.out
        if not isinstance(res, base.Result) or not isinstance(res.records, list) or not isinstance(res.coverage, dict):
            return base.failed(self.source, "bad_collector_result")
        return res


def _section(cfg: dict, source: str, timeout: float) -> dict:
    sec = dict(cfg.get(source) or {})
    sec.setdefault("timeout_s", max(1.0, timeout - 1.0))
    return sec


def _task_job(cfg: dict, binding, now: datetime):
    """-> (source, started _Job | failed Result) for one host task binding (see :func:`build`)."""
    from . import task_sources
    from .collectors import task_adapter
    if not isinstance(binding, task_sources.TaskBinding):
        return task_adapter.SOURCE, base.failed(task_adapter.SOURCE, "bad_task_binding")
    label, sec = binding.label, binding.section()
    policy = firewall.policy_of(cfg)
    if policy is not None:
        prov = policy["sources"].get(task_adapter.SOURCE) or firewall.UNKNOWN
        ok, reason = firewall.admit(policy, prov)
        sec[firewall.KEY] = firewall.Admission(source=task_adapter.SOURCE, provenance=prov, admitted=ok, reason=reason,
                                               environment=policy["environment"])

    def run(sec, now):
        return task_adapter.collect(sec, now, inventory=binding.inventory, mapping=binding.mapping, read=binding.read)
    return label, _Job(label, run, (sec, now), float(binding.timeout_s) + 1.0).start()


def build(cfg: dict, now: datetime, *, collectors: dict | None = None, task_binding=None) -> dict:
    """``task_binding``: an optional host :class:`ruby.task_sources.TaskBinding` -- one provider-neutral, read-only
    task source run beside the independent sources under its dynamic ``task_<16 hex>`` name (a wrong object is a
    failed ``tasks`` coverage entry, never a read). With a firewall policy it is admitted only by the operator's
    declaration for ``tasks`` (undeclared = ``unknown``). None: the snapshot is exactly the legacy one."""
    # planning firewall: injected / harness collector functions pass the same gate as the real ones
    fns = firewall.guard_collectors(cfg, collectors if collectors is not None else default_collectors(cfg))
    timeouts = cfg.get("timeouts_s") or {}

    def tmo(source):
        return float(timeouts.get(source, timeouts.get("default", ccfg.DEFAULT_TIMEOUTS["default"])))

    def on(source):
        return ccfg.enabled(cfg, source) and source in fns

    results: dict[str, base.Result] = {}
    jobs = {}
    if on("calendar"):
        jobs["calendar"] = _Job("calendar", fns["calendar"], (_section(cfg, "calendar", tmo("calendar")), now),
                                tmo("calendar")).start()
    for s in INDEPENDENT:
        if on(s):
            jobs[s] = _Job(s, fns[s], (_section(cfg, s, tmo(s)), now), tmo(s)).start()
    task_labels = set()
    if task_binding is not None:
        label, job = _task_job(cfg, task_binding, now)
        task_labels.add(label)
        if isinstance(job, base.Result):
            results[label] = job
        else:
            jobs[label] = job

    skip, skip_reason = False, None
    if "calendar" in jobs:
        results["calendar"] = jobs.pop("calendar").result()
        if not results["calendar"].coverage.get("ok"):
            skip, skip_reason = True, SKIP_REASON
        if on("travel"):
            if skip:
                results["travel"] = base.failed("travel", "calendar_unavailable")
            else:
                events = sorted(results["calendar"].records, key=lambda r: (r.get("start") or "", r["ref"]))
                results["travel"] = _Job("travel", fns["travel"], (_section(cfg, "travel", tmo("travel")), now,
                                                                     events), tmo("travel")).start().result()
    for s, job in jobs.items():
        results[s] = job.result()

    records = [r for res in results.values() for r in res.records if isinstance(r, dict)]
    records.sort(key=lambda r: (str(r.get("source")), str(r.get("ref"))))
    cov = sorted((base.coverage(s, bool(res.coverage.get("ok")), res.coverage.get("error"), len(res.records))
                  for s, res in results.items()), key=lambda c: c["source"])
    for c in cov:
        if c["source"] == "todoist":
            c["ref_prefix"] = todoist_ref_prefix(cfg)
        elif c["source"] in task_labels:
            from .task_sources import CONTRACT
            res = results[c["source"]].coverage
            c["task_contract"] = CONTRACT
            c["complete"] = bool(c["ok"] and res.get("task_contract") == CONTRACT and res.get("complete") is True)
    freshness = {}
    for s, res in results.items():
        if res.records:
            freshness[s] = res.records[0].get("fetched_at")
        else:
            freshness[s] = base.stamp(now) if res.coverage.get("ok") else None
    by_lane = dict.fromkeys(base.LANES, 0)
    for r in records:
        by_lane[r["lane"]] = by_lane.get(r["lane"], 0) + 1
    return {"schema": SCHEMA, "built_at": base.stamp(now), "records": records, "coverage": cov,
            "freshness": dict(sorted(freshness.items())), "skip_tick": skip, "skip_reason": skip_reason,
            "hash": decision_hash(records), "by_lane": by_lane, "total": len(records)}


def _round5(minutes):
    return None if minutes is None else int(5 * round(float(minutes) / 5))


def _round_ts(text):
    try:
        dt = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return text
    if dt.tzinfo is None:
        return text
    ts = round(dt.timestamp() / 300) * 300
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _normalize(r: dict) -> dict:
    src = str(r.get("source"))
    fam = FAMILY.get(src, src)
    fields = DECISION_FIELDS.get(fam) or (TASK_DECISION_FIELDS if TASK_SOURCE.fullmatch(fam) else None)
    out = {"source": fam, "ref": r.get("ref")}
    keys = fields if fields is not None else sorted(k for k in r if k not in NON_DECISION)
    for k in keys:
        if k not in r:
            continue
        v = r[k]
        if fam == "travel" and k == "minutes":
            v = _round5(v)
        elif fam == "travel" and k == "depart_by" and v:
            v = _round_ts(v)
        elif isinstance(v, list):
            v = sorted(v, key=lambda x: json.dumps(x, sort_keys=True))
        out[k] = v
    return out


def decision_hash(records: list) -> str:
    items = sorted(json.dumps(_normalize(r), sort_keys=True, separators=(",", ":"), default=str) for r in records)
    return hashlib.sha256("\n".join(items).encode()).hexdigest()


def summary(snap: dict) -> dict:
    """What the ticks row may hold: counts + coverage only, never record content."""
    return {"sources": snap["coverage"], "by_lane": snap["by_lane"], "total": snap["total"],
            "skip_tick": snap["skip_tick"], "skip_reason": snap["skip_reason"]}
