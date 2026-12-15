"""Daily metrics rollup ``metrics/daily.json`` (spec §7c), rebuilt from SQLite on every non-held tick.

Field names follow the dashboard sections (health, productivity, success, errors, tokens, findings).
Counts that S1 cannot produce yet are 0; ratios with no observations are ``{"value": null, "n": 0}``.
Aggregates only — never offer text or source content.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import math

from . import acting, asks as asks_mod, caps, native_offers, questions, safety, validate, win_io
from .schedule import BANDS, current_zone, local_day_bounds, to_local
from .store import iso

SCHEMA = 1
NATIVE_LIKE = native_offers.TRANSPORT_PREFIX + "%"   # deliveries.transport of a native notice handoff
DECISIONS = ("gated_off_band", "interval_not_due", "held", "lease", "ran_noop", "skipped_source", "gated_silent",
             "model_silent", "offer", "question", "failed", "skipped_busy", "skipped_offline")
# Ticks that got past the band/slot gates and evaluated something (S4: incl. failed and §8 skips).
RAN_DECISIONS = ("ran_noop", "gated_silent", "model_silent", "offer", "question", "failed", "skipped_busy",
                 "skipped_offline")
ERROR_FIELDS = ("invalid_model_output", "validator_rejections", "send_failures", "eta_errors", "scan_errors")
SENT_STATES = ("confirmed", "resolved")
SCAN_OUTCOMES = ("ok", "partial", "failed", "busy_timeout", "offline", "timeout", "http_error", "model_missing",
                 "budget_exceeded", "error", "config_invalid")
SCAN_ERROR_OUTCOMES = ("failed", "partial", "error", "config_invalid", "model_missing", "http_error")


def write_atomic(path: Path, doc: dict) -> None:
    """Same UTF-8 / LF bytes on every platform; :func:`ruby.win_io.replace` (bounded retry while a reader holds the
    file on Windows). A path Windows cannot hold is refused before the directory or temp file is created."""
    win_io.check_path_length(path, reserve=14)          # ".<name>.<8 random>.tmp" beside it
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(doc, fh, indent=1, sort_keys=True, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        win_io.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def percentile(values, p: float):
    """Nearest-rank percentile (p in 0..100); None for no values."""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    return vals[max(0, math.ceil(p / 100 * len(vals)) - 1)]


def _json(text):
    try:
        return json.loads(text) if isinstance(text, str) else text
    except ValueError:
        return None


def _count(doc, key: str) -> int:
    v = doc.get(key) if isinstance(doc, dict) else None
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def _ratio(num: int, den: int) -> dict:
    return {"value": round(100.0 * num / den, 1) if den else None, "n": den}


def dream_summary(conn, now: datetime | None = None) -> dict:
    """S12 dream cycle (counts only): the latest night's status and stage outcomes, consolidation counts, connected
    candidates and external stage outcomes."""
    out = {"last_run": None, "facts": {"merged": 0, "strengthened": 0, "decayed": 0, "retired": 0},
           "candidates_connected": 0, "queued": 0, "external": {"done": 0, "failed": 0, "timeout": 0,
                                                                "interrupted": 0}}
    row = conn.execute("SELECT * FROM dream_runs ORDER BY night DESC LIMIT 1").fetchone()
    if row is None:
        return out
    stages = {"done": 0, "skipped": 0, "failed": 0, "timeout": 0, "interrupted": 0, "running": 0}
    for s in conn.execute("SELECT stage, status, counts FROM dream_stages WHERE night = ?", (row["night"],)):
        if s["stage"].startswith("ext:"):
            if s["status"] in out["external"]:
                out["external"][s["status"]] += 1
            continue
        stages[s["status"]] = stages.get(s["status"], 0) + 1
        c = _json(s["counts"]) or {}
        if s["stage"] == "consolidate":
            retired = c.get("retired") if isinstance(c.get("retired"), dict) else {}
            out["facts"] = {"merged": _count(c, "merged") + _count(c, "merged_into_answer"),
                            "strengthened": _count(c, "strengthened"), "decayed": _count(c, "decayed"),
                            "retired": sum(v for v in retired.values() if isinstance(v, int))}
        elif s["stage"] == "connect":
            out["candidates_connected"] = _count(c, "stored")
        elif s["stage"] == "prepare":
            out["queued"] = _count(c, "queued")
    out["last_run"] = {"night": row["night"], "status": row["status"], "reason": row["reason"],
                       "attempts": row["attempts"], "wait_ms": row["wait_ms"], "finished_at": row["finished_at"],
                       "stages": stages}
    try:   # F6 (display only): a night left non-terminal after its window reads "<status> (window over)"
        from . import dream
        out["last_run"]["display"] = dream.display_status(row["status"], row["night"], now)
    except Exception:  # noqa: BLE001 — metrics never fail
        out["last_run"]["display"] = row["status"]
    return out


def changes_summary(conn, jcfg: dict | None) -> dict:
    """S14 spec §17 (counts only): tracked items, items at or above ``deferral_min``, the last observe stage's
    deferrals / sweeps / skipped, and the ``deferrals`` mode."""
    from . import changes, judge
    try:
        return changes.summary(conn, jcfg or judge.DEFAULTS)
    except Exception:  # noqa: BLE001 — metrics never fail
        return {"mode": (jcfg or judge.DEFAULTS).get("deferrals", "observe"), "tracked": 0, "at_or_above": 0}


def build(conn, now: datetime, cfg: dict, hold: bool, jcfg: dict | None = None) -> dict:
    local = to_local(now)
    day = local.date().isoformat()
    day_start, day_end = local_day_bounds(now)
    lo, hi = iso(day_start), iso(day_end)

    by_decision = dict.fromkeys(DECISIONS, 0)
    for row in conn.execute("SELECT decision, count(*) n FROM ticks WHERE local_date = ? GROUP BY decision", (day,)):
        by_decision[row["decision"]] = row["n"]
    reasons = {row["reason"]: row["n"] for row in conn.execute(
        "SELECT reason, count(*) n FROM ticks WHERE local_date = ? AND decision = 'lease' GROUP BY reason", (day,))}

    last = conn.execute("SELECT started_at, band, decision, reason FROM ticks ORDER BY id DESC LIMIT 1").fetchone()

    sent_by_band = {}
    lim = caps.offer_limits(conn, cfg, None, now)   # R6 r2: show the Controls limit when the Controls level governs
    for band in BANDS:
        n = conn.execute(f"SELECT count(*) FROM offers WHERE band = ? AND state IN ({','.join('?' * len(SENT_STATES))})"
                         " AND created_at >= ? AND created_at < ?", (band.name, *SENT_STATES, lo, hi)).fetchone()[0]
        if lim["source"] == "controls":   # one day cap over the whole local day, not a cap per band
            sent_by_band[band.name] = {"sent": n, "cap": lim["cap"], "cap_scope": "day", "cap_source": "controls",
                                       "day_cap": lim["day_cap"], "reserve": lim["reserve"]}   # cap = ticks' share
        else:
            sent_by_band[band.name] = {"sent": n, "cap": caps.cap_for(band, cfg["mode"], cfg["ramp"])}

    labels = {row["label"]: row["n"] for row in conn.execute(
        "SELECT f.label, count(*) n FROM feedback f JOIN offers o ON o.id = f.offer_id "
        "LEFT JOIN candidates c ON c.id = o.candidate_id "
        "WHERE f.recorded_at >= ? AND f.recorded_at < ? AND coalesce(c.counts_toward_precision, 1) = 1 "
        "GROUP BY f.label", (lo, hi))}
    useful, not_useful = labels.get("useful", 0), labels.get("not_useful", 0)

    asks = asks_mod.counts(conn, lo, hi)  # S6: by target and outcome; refusals never consume budget
    qcounts = questions.counts(conn, lo, hi)
    facts = conn.execute("SELECT coalesce(sum(inferred = 1), 0) inferred, coalesce(sum(inferred = 0), 0) answered "
                         "FROM learned_facts WHERE learned_at >= ? AND learned_at < ?", (lo, hi)).fetchone()
    send_failures = conn.execute("SELECT count(*) FROM offers o WHERE o.state = 'unconfirmed' AND o.updated_at >= ? "
                                 "AND o.updated_at < ? AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE "
                                 "d.offer_id = o.id AND d.transport LIKE ?)",   # a native handoff has no receipt
                                 (lo, hi, NATIVE_LIKE)).fetchone()[0]          # by design: never a send failure
    native = conn.execute("SELECT coalesce(sum(status = 'unconfirmed' AND error = ?), 0) pending, "
                          "coalesce(sum(status = 'unconfirmed' AND error = ?), 0) taken, "
                          "coalesce(sum(status = 'not_sent'), 0) lapsed FROM deliveries WHERE transport LIKE ? "
                          "AND attempted_at >= ? AND attempted_at < ?",
                          (native_offers.PENDING, native_offers.TAKEN, NATIVE_LIKE, lo, hi)).fetchone()

    # S3 session scan: counts only (outcomes, invalid model output, tokens, new candidates by lane).
    first_day = (local.date() - timedelta(days=13)).isoformat()
    scan_by_outcome = dict.fromkeys(SCAN_OUTCOMES, 0)
    scan_err_by_day: dict[str, int] = {}
    invalid_by_day: dict[str, int] = {}
    scan_tokens = scan_wait = 0
    for row in conn.execute("SELECT local_date, outcome, invalid_outputs, tokens_in, tokens_out, wait_ms FROM scans "
                            "WHERE local_date >= ? AND local_date <= ?", (first_day, day)):
        if row["outcome"] in SCAN_ERROR_OUTCOMES:
            scan_err_by_day[row["local_date"]] = scan_err_by_day.get(row["local_date"], 0) + 1
        invalid_by_day[row["local_date"]] = invalid_by_day.get(row["local_date"], 0) + (row["invalid_outputs"] or 0)
        if row["local_date"] == day:
            scan_by_outcome[row["outcome"]] = scan_by_outcome.get(row["outcome"], 0) + 1
            scan_tokens += (row["tokens_in"] or 0) + (row["tokens_out"] or 0)
            scan_wait += row["wait_ms"] or 0
    new_by_lane = {"personal": 0, "business": 0, "work": 0}
    for row in conn.execute("SELECT lane, count(*) n FROM candidates WHERE source = 'session_scan' AND created_at >= ? "
                            "AND created_at < ? GROUP BY lane", (lo, hi)):
        new_by_lane[row["lane"]] = row["n"]
    # S4 judgment: waits, latency, validator rules, invalid model output, would-send offers (counts only).
    jt = [dict(r) for r in conn.execute("SELECT decision, reason, wait_ms, latency_ms, validator_rule, judge_outcome, "
                                        "rejudged, sampler FROM ticks WHERE local_date = ?", (day,))]
    # R7: the local router chain. ``answered_by`` counts ticks an entry ANSWERED (``sampler.endpoint`` is written
    # only then); ``chain_passed_over`` counts, per entry, why it was passed over or failed ("outcome:error", from
    # ``sampler.attempts``). Both appear only when some of the day's ticks went through a chain.
    answered_by: dict[str, int] = {}
    passed_over: dict[str, dict[str, int]] = {}
    chained = False
    for r in jt:
        try:
            smp = json.loads(r["sampler"]) if r["sampler"] else {}
        except (TypeError, ValueError):
            smp = {}
        if not isinstance(smp, dict) or not isinstance(smp.get("attempts"), list):
            continue
        chained = True
        ep = smp.get("endpoint")
        if isinstance(ep, str):
            answered_by[ep] = answered_by.get(ep, 0) + 1
        for a in smp["attempts"]:
            if isinstance(a, dict) and isinstance(a.get("endpoint"), str) and a.get("endpoint") != ep:
                why = f"{a.get('outcome')}:{a.get('error')}"
                per = passed_over.setdefault(a["endpoint"], {})
                per[why] = per.get(why, 0) + 1
    waits = [r["wait_ms"] for r in jt if r["wait_ms"] is not None]
    attempts = len(waits)
    offline = sum(1 for r in jt if r["decision"] == "skipped_offline")
    by_rule = dict.fromkeys(validate.RULES, 0)
    for r in jt:
        if r["validator_rule"]:
            by_rule[r["validator_rule"]] = by_rule.get(r["validator_rule"], 0) + 1
    tick_invalid_by_day: dict[str, int] = {}
    validator_by_day: dict[str, int] = {}
    for row in conn.execute("SELECT local_date, sum(reason LIKE 'invalid:%') inv, sum(validator_rule IS NOT NULL) val "
                            "FROM ticks WHERE local_date >= ? AND local_date <= ? GROUP BY local_date", (first_day, day)):
        tick_invalid_by_day[row["local_date"]] = row["inv"] or 0
        validator_by_day[row["local_date"]] = row["val"] or 0
    offers_today = conn.execute("SELECT coalesce(sum(shadow = 1), 0) shadow, coalesce(sum(shadow = 0), 0) live, "
                                "coalesce(sum(kind = 'question'), 0) questions FROM offers WHERE created_at >= ? "
                                "AND created_at < ?", (lo, hi)).fetchone()
    judge_outcomes: dict[str, int] = {}
    for r in jt:
        if r["judge_outcome"]:
            judge_outcomes[r["judge_outcome"]] = judge_outcomes.get(r["judge_outcome"], 0) + 1

    # S5 delivery + shadow digest (counts only).
    send_alerts = conn.execute("SELECT count(*) FROM send_alerts WHERE at >= ? AND at < ?", (lo, hi)).fetchone()[0]
    sent_live = conn.execute("SELECT count(*) FROM deliveries WHERE status = 'confirmed' AND attempted_at >= ? "
                             "AND attempted_at < ?", (lo, hi)).fetchone()[0]
    dig = conn.execute("SELECT coalesce(sum(state = 'confirmed'), 0) posted, coalesce(sum(state = 'unconfirmed'), 0) "
                       "unconfirmed FROM digest_items WHERE created_at >= ? AND created_at < ?", (lo, hi)).fetchone()
    shadow_labels = dict.fromkeys(("useful", "not_useful", "tune", "no_reaction"), 0)
    for row in conn.execute("SELECT label, count(*) n FROM digest_items WHERE label IS NOT NULL AND labelled_at >= ? "
                            "AND labelled_at < ? GROUP BY label", (lo, hi)):
        shadow_labels[row["label"]] = row["n"]

    # Outbound secret gate (counts only): validator rejections, refused cloud asks, learned facts never stored.
    secret_facts = 0
    for row in conn.execute("SELECT stores, memory FROM scans WHERE local_date = ?", (day,)):
        stores = _json(row["stores"])
        if isinstance(stores, dict):
            secret_facts += sum(_count(v, "secret_facts_blocked") for v in stores.values())
        secret_facts += _count(_json(row["memory"]), "secret_facts_blocked")
    secret_asks = conn.execute("SELECT count(*) FROM asks WHERE status = 'refused' AND reason = 'secret' "
                               "AND asked_at >= ? AND asked_at < ?", (lo, hi)).fetchone()[0]
    blocked = {"outgoing_text": by_rule.get("secret", 0), "asks": secret_asks, "facts": secret_facts}

    tick_tokens = conn.execute("SELECT coalesce(sum(coalesce(tokens_in, 0) + coalesce(tokens_out, 0)), 0) FROM ticks "
                               "WHERE local_date = ?", (day,)).fetchone()[0]

    days = []
    for back in range(13, -1, -1):
        d = (local.date() - timedelta(days=back)).isoformat()
        entry = {"date": d, **dict.fromkeys(ERROR_FIELDS, 0)}
        entry["scan_errors"] = scan_err_by_day.get(d, 0)
        entry["invalid_model_output"] = invalid_by_day.get(d, 0) + tick_invalid_by_day.get(d, 0)
        entry["validator_rejections"] = validator_by_day.get(d, 0)
        if d == day:
            entry["send_failures"] = send_failures
        days.append(entry)

    return {
        "schema": SCHEMA,
        "generated_at": iso(now),
        "date": day,
        "tz": current_zone().key,
        "mode": cfg["mode"],
        "ramp": cfg["ramp"],
        "health": {
            "last_tick": dict(last) if last else None,
            "router_availability_pct": _ratio(attempts - offline, attempts),  # ticks that contacted the router
            # R7: {"primary": n, "lan-gpu": n, ...} + passed-over reasons; only when a router chain was used today
            **({"answered_by": answered_by, "chain_passed_over": passed_over} if chained else {}),
            "hold": hold,
            "open_incidents": 0,
        },
        "productivity": {
            "ticks_run": sum(by_decision[d] for d in RAN_DECISIONS),
            "gated_silent": by_decision["gated_silent"],
            "model_silent": by_decision["model_silent"],
            "skipped_offline": by_decision["skipped_offline"],
            "skipped_busy": by_decision["skipped_busy"],
            "skipped_gpu_lease": reasons.get("gpu_lease", 0) + sum(
                1 for r in jt if r["decision"] == "skipped_busy" and r["reason"] == "gpu_lease"),
            "skipped_other": reasons.get("tick_in_flight", 0) + by_decision["skipped_source"],
            "failed": by_decision["failed"],
            "offers_judged": by_decision["offer"],
            "shadow_would_send": offers_today["shadow"],
            "offers_prepared": offers_today["live"],
            "rejudged": sum(1 for r in jt if r["rejudged"]),
            "judge_outcomes": judge_outcomes,
            "wait_ms_p50": percentile(waits, 50),
            "wait_ms_p95": percentile(waits, 95),
            "ticks_by_decision": by_decision,
            "offers_sent_by_band": sent_by_band,
            "questions_asked": max(offers_today["questions"], qcounts["asked"]),
            "offers_sent": sent_live,
            "digest_posted": dig["posted"],
            "digest_unconfirmed": dig["unconfirmed"],
            # W2 native notices handed off today (counts only): waiting, printed by the notice job, lapsed unsent
            "native_notices": {"pending": native["pending"], "taken": native["taken"], "lapsed": native["lapsed"]},
            "questions_answered": qcounts["answered"],
            "questions_expired": qcounts["expired"],
            "profile_asks": {"asked": asks["asked"], "answered": asks["answered"], "refused": asks["refused"],
                             "by_target": asks["by_target"]},
            "ask_budget": {"used": asks["asked"], "max": asks_mod.DAILY_MAX},
            "scans": scan_by_outcome,
            "scan_wait_ms": scan_wait,
        },
        "success": {
            "useful": useful,
            "not_useful": not_useful,
            "tune": labels.get("tune", 0),
            "no_reaction": labels.get("no_reaction", 0),
            "precision": _ratio(useful, useful + not_useful),
            "acted_on": 0,
            "recall_sample": {"value": None, "n": 0},
            "shadow_labels": shadow_labels,
        },
        "errors": {**dict.fromkeys(ERROR_FIELDS, 0), "send_failures": send_failures, "send_alerts": send_alerts,
                   "scan_errors": scan_err_by_day.get(day, 0),
                   "invalid_model_output": invalid_by_day.get(day, 0) + tick_invalid_by_day.get(day, 0),
                   "validator_rejections": sum(by_rule.values()), "validator_rejections_by_rule": by_rule,
                   "days": days},
        "tokens": {
            "local_tokens": scan_tokens + tick_tokens,
            "latency_ms_p50": percentile([r["latency_ms"] for r in jt], 50),
            "latency_ms_p95": percentile([r["latency_ms"] for r in jt], 95),
            "cloud_tokens_profile_asks": asks["cloud_tokens"],
            "local_tokens_profile_asks": asks["local_tokens"],
            "est_usd_cloud": 0.0,
        },
        "dream": dream_summary(conn, now),
        "safety": safety.summary(conn, cfg, now),
        "hands": acting.summary(conn, now),  # S10: levels + proposals by type/level (counts only)
        "changes": changes_summary(conn, jcfg),  # S14: deferral observation (counts only)
        "findings": {
            "session_scan_new_by_lane": new_by_lane,
            "learned_facts_added": {"inferred": facts["inferred"], "answered": facts["answered"]},
            "secrets_blocked": blocked,
            "latest": [],
        },
    }
