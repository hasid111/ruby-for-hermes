"""The judgment step of a tick (S4/S5, spec §5–§8, §10). Shadow mode never calls the sender; pilot sends.

Order, once the slot is due and judgment is configured (``collectors.json`` + ``router.json``):
1. Snapshot (S2) + open session-scan candidates (S3) -> one record list; a partial calendar skips (``skipped_source``).
2. Wake gate (``wake.evaluate``) against the last *successfully judged* state. No wake -> ``gated_silent`` and no
   router traffic at all.
3. §8 wait-for-busy: ``router.wait_ready`` up to the band deadline (``judge.json`` ``deadlines_s``; the tick keeps its
   single-flight lease meanwhile). Deadline passed -> ``skipped_busy``; offline -> ``skipped_offline`` — S14.3: only
   after re-polling an offline router for ``offline_grace_s`` (default 90 s, never past the band deadline; the count
   is recorded as ``offline_retries``). After a wait
   longer than ``rejudge_after_s`` (5 min) the snapshot is re-collected at the real current time and re-gated.
4. Judgment (``judge.judge``; it re-polls, normally instantly). S14.3: a transport error before any response
   (RemoteDisconnected / reset / first-byte timeout) re-sends the request at most once while time remains
   (``transport_retries``); a request that got any response is never re-sent. If *that* call waited > 5 min (the
   GPU was taken between poll and request), the snapshot is re-collected and the judgment repeated once
   (``rejudged``).
5. Invalid output -> ``failed`` (``invalid:<reason>``); offer/question -> ``validate.validate`` (lane policy; S13.1: the
   WORK context includes WORK-lane / local_only learned facts, ``validate.fact_records``) ->
   rejection ``failed`` (``validator:<rule>``). Neither advances the wake state; neither consumes the slot.
6. A usable judgment (silent, or a validated offer/question) advances the wake state (``last_evaluated_hash``).
7. Delivery gates *after* validation, at the real post-wait time: HOLD re-checked (``held``), band unchanged (``band_changed``), not expired,
   question rules (S6 ``ruby/questions.py``: ≤ 1/day ``question_budget``, never overnight, never the same normalized
   question ``question_repeat`` or item ``question_item_repeat`` within 30 days, never when an answer already settles
   it ``question_answered``; an asked question gets a ``questions`` row), the S13.1 per-topic cooldown / feedback
   mute (``ruby.cooldown``: ``cooldown`` / ``muted`` / S14.2 ``acknowledged`` / S14.4 ``followup_cap``; the offer's
   validated ``related_refs`` join its topic; silent, shadow and pilot alike; the topic is recorded once the
   offer reached the user; S14.4: a passed commitment owes one check-in, ``ruby.commitments``),
   then caps/spacing (``caps.send_decision``; R6: the Controls level's day cap / gap when Controls is in force, else
   the legacy ramp, ``caps.offer_limits``; shadow is uncapped) and, on a fresh live install's install day, the
   first-day guard (``caps.first_day_block``: ≤ 2 live texts in total, ``first_day_cap``). Passing offers are
   written to ``offers`` as
   ``prepared`` — ``shadow = 1`` in shadow mode (never sent; the S5 shadow digest shows it).
8. S5, pilot only: ``sender.deliver_offer`` re-validates the text, writes ``send_claimed`` and makes one
   ``sendMessage`` call (``sent`` / ``unconfirmed`` / ``send_refused:<why>``). Shadow mode has no code path to it.
   S10 (spec §15.4): an offer's optional ``proposed_action`` (or, for a dream-connect candidate, its stored one) is
   checked in code before the validator (``acting.check_proposed``: allowlist, param schema, lane, budget, level). A
   rejected action leaves a plain offer (``action_outcome = rejected:<code>``). practice / ask add one generic line
   to the offer text ("would …" / "React 👍 and I'll …") and a proposal row linked to the offer; act sends nothing up
   front — after the delivery gates the request goes to hands and the report follows (``acting.collect``).
Tick focus (2026-12-04): before any router traffic, ``_held_back`` lists the records Ruby must not offer now — the
record's own topic is cooling down / muted / acknowledged / at its follow-up cap (the same ``cooldown.block_reason``
and parameters as the delivery gate, item keys only) or the user is handling it (``ruby.handling``). Held records stay
in the prompt as context under a ``NOT NOW`` section; if every record is held the tick ends ``gated_silent`` /
``all_held_back:<reasons>`` with no model call (wake state not advanced). If the judge still picks an item the topic gate or a
handling marker blocks, it is re-judged once (``refocus``) with that ref added to NOT NOW — only when no stale-snapshot
re-judgment happened, so a tick never makes more than two judge requests. Windows, caps and every gate are unchanged.
Planning policy: right after ``commitments.observe`` the fresh collected snapshot (unfiltered, trusted sources only) feeds
``planning_dates.observe`` and ``planning_verify.reconcile_pending`` (``ruby.planning_policy.fresh_snapshot``); owner-approved
learned rules (``ruby.steering.learned_*`` -> ``ruby.planning_learn``) are applied in code -- quiet_source / quiet_before records join the pre-judge held-back set (``learned:<kind>``; all
held -> no model call), a pick of one is refocused once and otherwise dropped at the delivery gate, and a
flag_incomplete rule appends its fixed note to a statement made while its source could not be fully checked (dropped
as ``learned_flag_unfit`` if the flagged text fails the validator, never sent unflagged).
Beta 6 model4: with an explicit Hermes model route (``router.json`` ``"client": "hermes"``, a host-injected
``hermes_model.HermesModel``) step 3 waits with ``router.wait_available`` (no GPU / slot / idle claim; every revocation,
budget and network check runs there) and step 4 names its scope (``purpose="judge"``) and the prompt's WORK /
local-only taint (``restricted``), so a cloud route refuses a tainted snapshot before any request. A refusal ends the
tick ``failed`` / ``router:error:refused:<code>``; nothing is judged and nothing falls back. Other clients are unchanged.
Beta 6 runtime6: ``run(task_binding=..., channel_binding=...)`` come from the user's saved choices
(``ruby.provider_runtime``). A task binding joins the snapshot (``snapshot.build(task_binding=)``) and, after the
planning policy, ``task_sources.sync_snapshot`` writes its items to the dates ledger; a channel binding is passed to
``sender.deliver_offer`` so a pilot offer goes only to that private chat. Without them nothing changes.
9. S5: the final records of every gated/judged tick are saved for the bench (``tick_snapshots``, mail bodies
   dropped, 14 days) unless ``digest.json`` ``capture_snapshots`` is false.
The tick row gets gate decision/reason, wait/polls, hashes, sampler, tokens, latency and refs — never offer text,
record content or prompts.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from . import (acting, actions, caps, changes, commitments, controls, cooldown, findings, handling, judge, learned,
               planning_policy, patterns, prompt, questions, router as router_mod, saferender, sender, snapshot,
               steering, store, task_sources, threads, validate, wake)
from .collectors import base
from .router import Router
from .schedule import WEEKDAY_LANES, current_zone, band_at, local_day_bounds, to_local, to_utc, weekday_lane_ok

QUESTION_REPEAT_DAYS = questions.REPEAT_DAYS
CANDIDATE_LIMIT = 50
DEFERRED_LIMIT = 500  # S14.1: not_before times handed to the wake gate (newest first)
ROUTER_SKIPS = {"busy_timeout": "skipped_busy", "offline": "skipped_offline", "budget_exceeded": "gated_silent"}


def _finish(rec: dict, decision: str, reason: str, outcome: str, now: datetime) -> None:
    rec.update(decision=decision, reason=reason, outcome=outcome, finished_at=store.iso(now))


def candidate_records(conn, now: datetime, intake_cfg: dict | None = None, *,
                      band: str | None = None) -> tuple[list, list]:
    """Open, unexpired session-scan, dream-connect (S12) and configured sidecar candidates as snapshot records.
    Candidates in today's dream ``prepare`` queue come first, in queue rank order; the rest follow newest first.
    S14.1: expiry and ``not_before`` are filtered in SQL before the ``LIMIT`` (stale rows can no longer fill it); the
    ``not_before`` times of every eligible deferred candidate are still returned for ``wake.evaluate``. With ``band``
    given and work-lane items not offerable in it (``schedule.weekday_lane_ok``), business / work candidates take no slot."""
    sources = tuple((intake_cfg or {}).get("sources", {}))
    enabled = " OR ".join("intake_source = ?" for _ in sources)
    source_filter = ("source IN ('session_scan', 'dream_connect', '" + commitments.SOURCE + "')"
                     + (f" OR ({enabled})" if enabled else ""))
    lane_filter = ("" if band is None or weekday_lane_ok(band) else
                   " AND c.lane NOT IN (" + ", ".join(f"'{lane}'" for lane in WEEKDAY_LANES) + ")")
    at = store.iso(now)
    base_where = (
        "FROM candidates c WHERE status = 'open' AND (" + source_filter + ") "
        "AND (c.expires_at IS NULL OR julianday(c.expires_at) > julianday(?))" + lane_filter + " "
        "AND NOT EXISTS (SELECT 1 FROM mutes m WHERE m.namespace = c.mute_namespace "
        "AND m.item_ref = c.intake_item_ref) "
    )
    query = (
        "SELECT id, item_ref, lane, kind, text, due, local_only, not_before, expires_at, created_at, source, "
        "intake_source, intake_item_ref, intake_deadline, intake_live, counts_toward_precision, mute_namespace, payload, "
        "(SELECT q.rank FROM dream_queue q WHERE q.candidate_id = c.id AND q.for_date = ?) AS queue_rank "
        + base_where +
        "AND (c.not_before IS NULL OR julianday(c.not_before) <= julianday(?)) "
        "ORDER BY queue_rank IS NULL, queue_rank, id DESC LIMIT ?"
    )
    rows = conn.execute(query, (to_local(now).date().isoformat(), *sources, at, at, CANDIDATE_LIMIT)).fetchall()
    deferred = [datetime.fromisoformat(r[0]) for r in conn.execute(
        "SELECT c.not_before " + base_where + "AND c.not_before IS NOT NULL "
        "ORDER BY julianday(c.not_before) DESC LIMIT ?", (*sources, at, DEFERRED_LIMIT))]
    recs = []
    for r in rows:
        if r["expires_at"] and to_utc(datetime.fromisoformat(r["expires_at"])) <= to_utc(now):
            continue  # belt and braces: SQL already filtered
        if r["not_before"] and to_utc(datetime.fromisoformat(r["not_before"])) > to_utc(now):
            continue  # deferred: not shown until not_before
        source = r["source"]
        ref = r["item_ref"]
        fields = {"candidate_id": r["id"]}
        if source == "dream_connect" and r["payload"]:  # S10: a stored, text-free proposed action rides along
            try:
                stored = json.loads(r["payload"]).get("proposed_action")
            except (ValueError, AttributeError):
                stored = None
            if isinstance(stored, dict):
                fields["proposed_action"] = stored
            try:  # S13: the learned patterns the dream connected this candidate with
                pids = json.loads(r["payload"]).get("pattern_ids")
            except (ValueError, AttributeError):
                pids = None
            if isinstance(pids, list) and pids:
                fields["pattern_ids"] = [str(x) for x in pids][:8]
            cited = _cited_refs(conn, r["payload"])  # S13.1: the refs it combines = its cooldown topic
            if cited:
                fields["cited_refs"] = cited
        if source == commitments.SOURCE and r["payload"]:  # S14.4: a check-in cites the item it is about
            cited = _cited_refs(conn, r["payload"])
            if cited:
                fields["cited_refs"] = cited
        if r["intake_source"]:
            source = f"ext:{r['intake_source']}"
            ref = f"{source}:{r['intake_item_ref']}"
            fields.update(intake_source=r["intake_source"], intake_item_ref=r["intake_item_ref"],
                          intake_deadline=bool(r["intake_deadline"]), intake_live=r["intake_live"],
                          counts_toward_precision=bool(r["counts_toward_precision"]),
                          mute_namespace=r["mute_namespace"])
        recs.append(base.record(r["lane"], source, ref, r["created_at"], kind=r["kind"], text=r["text"], due=r["due"],
                                local_only=bool(r["local_only"]), **fields))
    return recs, deferred


def _cited_refs(conn, payload) -> list[str]:
    """A dream-connect candidate's cited refs (payload ``refs``); ``cand:<id>`` resolves to that candidate's ref."""
    try:
        refs = json.loads(payload).get("refs")
    except (TypeError, ValueError, AttributeError):
        return []
    out = []
    for ref in refs if isinstance(refs, list) else []:
        ref = str(ref)
        if ref.startswith("cand:") and ref[5:].isdigit():
            row = conn.execute("SELECT item_ref, intake_source, intake_item_ref FROM candidates WHERE id = ?",
                               (int(ref[5:]),)).fetchone()
            if row is not None and row["item_ref"]:
                ref = (f"ext:{row['intake_source']}:{row['intake_item_ref']}" if row["intake_source"]
                       else row["item_ref"])
        if ref not in out:
            out.append(ref)
    return out[:cooldown.MAX_KEYS]


def _facts_from_rows(rows) -> list[dict]:
    out = []
    for r in rows:
        try:
            ev = json.loads(r["evidence_ref"]) if r["evidence_ref"] else []
        except (TypeError, ValueError):
            ev = [r["evidence_ref"]]
        out.append({"fact": r["fact"], "category": r["category"], "topic": r["topic"], "inferred": r["inferred"],
                    "source": r["source"], "lane": r["lane"], "local_only": r["local_only"],
                    "confidence": r["confidence"], "updated_at": r["updated_at"] or r["learned_at"],
                    "evidence_ref": ev if isinstance(ev, list) else [str(ev)]})
    return out


def _facts(conn) -> list[dict]:
    """Active facts for the prompt; S14.1 adds the selection inputs (lane, local_only, confidence, recency, evidence
    refs) — all already stored, none of them new content."""
    return _facts_from_rows(learned.active_facts(conn))


def _fact_allowed(r, allow_lanes: set[str]) -> bool:
    if r["local_only"]:
        return False
    return (r["lane"] or "work") in allow_lanes


def _expires(item: dict, refs: dict, now: datetime) -> datetime:
    t = wake.item_time(item, refs)
    if t is not None and to_utc(t) > to_utc(now):
        return t
    band = band_at(now)
    if band is None:
        return now
    return datetime.combine(to_local(now).date(), band.end, tzinfo=current_zone())


def questions_left(conn, now: datetime) -> int:
    return questions.questions_left(conn, now)


def _pilot_counts(conn, band_name: str, now: datetime) -> tuple[int, datetime | None]:
    lo, hi = local_day_bounds(now)
    n = conn.execute("SELECT count(*) FROM offers WHERE shadow = 0 AND band = ? AND state != 'expired' "
                     "AND created_at >= ? AND created_at < ?", (band_name, store.iso(lo), store.iso(hi))).fetchone()[0]
    last = conn.execute("SELECT max(created_at) FROM offers WHERE shadow = 0 AND state != 'expired'").fetchone()[0]
    return n, (datetime.fromisoformat(last) if last else None)


def _live_today(conn, now: datetime) -> int:
    """Live texts today across all bands (same counting as the per-band caps) — the first-day guard's input."""
    lo, hi = local_day_bounds(now)
    return conn.execute("SELECT count(*) FROM offers WHERE shadow = 0 AND state != 'expired' AND created_at >= ? "
                        "AND created_at < ?", (store.iso(lo), store.iso(hi))).fetchone()[0]


class _Snap:
    def __init__(self, conn, rec, ccfg, collectors, jcfg, band_name, intake_cfg=None, shadow=False,
                 task_binding=None, allow_lanes: set[str] | None = None):
        self.conn, self.rec, self.ccfg, self.collectors, self.jcfg, self.band, self.intake_cfg = (
            conn, rec, ccfg, collectors, jcfg, band_name, intake_cfg)
        self.task_binding = task_binding
        self.shadow = bool(shadow)
        self.allow_lanes = set(allow_lanes) if allow_lanes is not None else None
        self.lane_dropped = 0
        raw_facts = learned.active_facts(conn)
        if self.allow_lanes is not None:
            raw_facts = [r for r in raw_facts if _fact_allowed(r, self.allow_lanes)]
        self.facts = _facts_from_rows(raw_facts)
        # S13.1 (G2): local_only / WORK-lane facts are rendered to the judge, so the validator's WORK context covers them
        self.restricted = validate.fact_records(raw_facts)
        self.profile_hash = prompt.profile_hash(self.facts)
        self.label = ((ccfg or {}).get("lane_labels") or {}).get("work") or validate.DEFAULT_LANE_LABEL
        self.rules = prompt.rules_version(self.label)
        self.prev = store.get_wake_state(conn)
        self.last_records = None

    def collect(self, now: datetime):
        """-> (records, gate) or None after recording ``skipped_source``."""
        try:
            if self.task_binding is None:
                snap = snapshot.build(self.ccfg, now, collectors=self.collectors)
            else:
                snap = snapshot.build(self.ccfg, now, collectors=self.collectors, task_binding=self.task_binding)
        except Exception:  # noqa: BLE001
            _finish(self.rec, "skipped_source", "snapshot_error", "skipped", now)
            return None
        self.rec["coverage"] = snapshot.summary(snap)
        self.rec["source_freshness"] = snap["freshness"]
        if snap["skip_tick"]:
            _finish(self.rec, "skipped_source", snap["skip_reason"], "skipped", now)
            return None
        self.rec["snapshot_hash"] = snap["hash"]
        try:  # S14.4: items that left / came back; commitments of completed items close silently (before the
            # candidates are read, so a closed check-in is not shown)
            commitments.observe(self.conn, snap["records"], snap["coverage"], now, self.shadow)
        except Exception:  # noqa: BLE001 — bookkeeping never breaks a tick
            pass
        # planning policy: the fresh, unfiltered, trusted snapshot feeds the dates ledger and the Todoist reconcile (own
        # savepoints, never raises), and today is marked for the applied learned rules
        planning_policy.fresh_snapshot(self.conn, snap, now, ccfg=self.ccfg)
        if self.task_binding is not None:   # runtime6: the chosen task source's items into the dates ledger
            task_sources.sync_snapshot(self.conn, snap, now)   # never raises; content-free counts
        steering.learned_expose(self.conn, now)
        try:  # tick focus: a "done" marker ends once the item is completed (gone from its source / due date moved)
            handling.settle(self.conn, snap["records"], snap["coverage"], now)
        except Exception:  # noqa: BLE001 — a marker problem never breaks a tick
            pass
        cands, deferred = candidate_records(self.conn, now, self.intake_cfg, band=self.band)
        records = snap["records"] + cands
        try:  # S14 spec §17: ``deferrals`` record feature in hint mode only; a failure never breaks a tick
            records = changes.annotate(self.conn, records, self.jcfg, now, shadow=self.shadow)
        except Exception:  # noqa: BLE001
            records = snap["records"] + cands
        if self.allow_lanes is not None:
            kept = [r for r in records if (r.get("lane") or "work") in self.allow_lanes]
            self.lane_dropped = len(records) - len(kept)
            records = kept
        else:
            self.lane_dropped = 0
        self.last_records = records
        try:  # S14.4: a recently offered timed task entering due-within-3-h wakes the gate
            deferred = list(deferred) + cooldown.wake_times(self.conn, records, now, self.shadow,
                                                            float(self.jcfg.get("thread_days", 7)) or 7)
        except Exception:  # noqa: BLE001
            pass
        g = wake.evaluate(self.prev, records=records, coverage=snap["coverage"], now=now, band=self.band,
                          profile_hash=self.profile_hash, rules_version=self.rules, deferred=deferred,
                          max_silence_s=float(self.jcfg["max_silence_h"]) * 3600)
        self.rec["gate"] = "wake" if g.wake else "silent"
        self.rec["gate_reason"] = ",".join(g.reasons)
        self.rec["profile_hash"] = self.profile_hash
        return records, g


CAPTURED_DECISIONS = ("gated_silent", "model_silent", "offer", "question")
SEND_OUTCOMES = {"confirmed": ("sent", "sent"), "unconfirmed": ("unconfirmed", "unconfirmed")}


def run(conn, rec: dict, *, cfg: dict, ccfg: dict, jcfg: dict, router, now: datetime, collectors, clock,
        held=lambda: False, data=None, transport=None, capture: bool = True, intake_cfg: dict | None = None,
        task_binding=None, channel_binding=None) -> None:
    band_name = band_at(now).name
    snapper = _Snap(conn, rec, ccfg, collectors, jcfg, band_name, intake_cfg, shadow=cfg.get("mode") == "shadow",
                    task_binding=task_binding,
                    allow_lanes=router_mod.allowed_lanes(getattr(router, "cfg", {}) or {}))
    try:
        _run(conn, rec, snapper, cfg=cfg, jcfg=jcfg, router=router, now=now, clock=clock, held=held, data=data,
             transport=transport, band_name=band_name, channel_binding=channel_binding)
    finally:
        if capture and rec.get("decision") in CAPTURED_DECISIONS and snapper.last_records is not None:
            try:
                store.save_snapshot(conn, rec["tick_id"], now, band_name, snapper.last_records, snapper.facts)
            except Exception:  # noqa: BLE001 — bench capture must never fail a tick
                pass


def _run(conn, rec: dict, snapper: "_Snap", *, cfg: dict, jcfg: dict, router, now: datetime, clock, held, data,
         transport, band_name: str, channel_binding=None) -> None:
    t0 = clock()

    def cur() -> datetime:
        return now + timedelta(seconds=max(0.0, clock() - t0))

    def remaining() -> float:
        return max(0.0, float(jcfg["deadlines_s"][band_name]) - (clock() - t0))

    limit_ms = float(jcfg["rejudge_after_s"]) * 1000
    got = snapper.collect(now)
    if got is None:
        return
    if data is not None:
        try:  # R6 r4 (review R3 finding 2): labelled places in WORK mail / note bodies join the place denylist
            validate.remember_body_places(data, got[0], now)
        except Exception:  # noqa: BLE001 — bookkeeping never fails a tick
            pass
    records, g = got
    if data is not None and _busy_gate(conn, Path(data), records, now):  # Controls v0.1: busy meeting, no judgment
        _finish(rec, "gated_off_band", "controls_busy", "silent", now)
        return
    if not g.wake:
        _finish(rec, "gated_silent", "no_change", "silent", now)
        return
    hb = _held_back(conn, records, now, cfg, jcfg)
    if _all_held(records, hb, rec):  # tick focus: nothing offerable now -> no router wait, no model call
        _finish(rec, "gated_silent", _held_reason(hb), "silent", now)
        return

    rec.update(wait_ms=0, polls=0, rejudged=0, tokens_in=0, tokens_out=0, offline_retries=0, transport_retries=0)
    grace = float(jcfg.get("offline_grace_s", judge.DEFAULTS["offline_grace_s"]))  # S14.3; capped by remaining()
    hermes = isinstance(router, Router) and router.hermes is not None   # Beta 6 model4 (see the docstring)
    try:
        pre = (router.wait_available if hermes else router.wait_ready)(remaining(), offline_grace_s=grace)
    except Exception as exc:  # noqa: BLE001
        _finish(rec, "failed", f"router:error:{type(exc).__name__}", "failed", cur())
        return
    rec["wait_ms"] += pre.wait_ms
    rec["polls"] += pre.polls
    rec["offline_retries"] += pre.offline_retries
    if pre.outcome != "ok":
        _skip(rec, pre.outcome, pre.wait_reason or pre.error, cur())
        return
    if pre.wait_ms > limit_ms:
        rec["rejudged"] = 1
        got = snapper.collect(cur())
        if got is None:
            return
        records, g = got
        if not g.wake:
            _finish(rec, "gated_silent", "no_change", "silent", cur())
            return
        hb = _held_back(conn, records, cur(), cfg, jcfg)
        if _all_held(records, hb, rec):
            _finish(rec, "gated_silent", _held_reason(hb), "silent", cur())
            return

    label = snapper.label
    refocused = False
    requests = 0  # judge requests this tick: never more than 2 (lease_ttl budgets the wait + 2 requests)
    spent, bases = 0.0, set()   # provider5: cost attributed to this tick's Hermes requests (see the router)
    tdays = int(jcfg.get("thread_days", judge.DEFAULTS["thread_days"]))
    tchars = int(jcfg.get("thread_chars", judge.DEFAULTS["thread_chars"]))
    steer = steering.section(conn, data, now)   # the user's steering page (switch on, checked page) or None
    while True:
        try:  # S14.4: what Ruby already said about the records (a thread problem never breaks a tick)
            th = threads.collect(conn, records, cur(), shadow=snapper.shadow, days=tdays) if tchars > 0 else {}
        except Exception:  # noqa: BLE001
            th = {}
        ceff, _ = controls.for_conn(conn, cur())
        p = prompt.build(records, cur(), band=band_name, facts=snapper.facts, changed=g.changed,
                         preferences=ceff.preferences_prompt() if ceff is not None else None,
                         questions_left=questions_left(conn, cur()), max_chars=int(jcfg["snapshot_chars"]),
                         hints=_hints(conn, records, cur(), jcfg), hint_k=int(jcfg["pattern_hints"]),
                         hint_chars=int(jcfg["pattern_hint_chars"]), lane_label=label,
                         profile_chars=int(jcfg.get("profile_chars", prompt.PROFILE_CHARS)), threads=th,
                         thread_chars=tchars, held_back=hb, steering=steer)
        dropped_by = dict(p.dropped_by_source)
        prompt_dropped = p.dropped
        if snapper.lane_dropped:
            dropped_by["lane_guard"] = dropped_by.get("lane_guard", 0) + snapper.lane_dropped
            prompt_dropped += snapper.lane_dropped
        rec.update(records_total=p.records_total, records_shown=p.records_shown, prompt_dropped=prompt_dropped,
                   dropped_by_source=dropped_by, profile_facts_total=p.profile_facts_total,
                   profile_facts_shown=p.profile_facts_shown, profile_chars=p.profile_chars,  # S14.1: counts only
                   thread_items_shown=p.thread_items_shown, thread_chars=p.thread_chars)     # S14.4: counts only
        route_kw = {"purpose": "judge", "restricted": bool(p.work_taint)} if hermes else {}
        j = judge.judge(router, p, remaining(), offline_grace_s=grace, transport_retries=1, **route_kw)
        requests += 1
        r = j.result
        rec["wait_ms"] += r.wait_ms
        rec["polls"] += r.polls
        rec["offline_retries"] += r.offline_retries
        rec["transport_retries"] += r.transport_retries
        rec["tokens_in"] += r.tokens_in or 0
        rec["tokens_out"] += r.tokens_out or 0
        sampler = r.sampler or None
        if hermes and isinstance(sampler, dict) and "cost_usd" in sampler:   # provider5: the tick's whole charge
            spent = round(spent + float(sampler["cost_usd"]), 9)
            bases.add(sampler.get("cost_basis"))
        if hermes and bases and isinstance(sampler, dict):
            sampler = dict(sampler, cost_usd=spent, cost_basis=next(
                b for b in ("reserved", "reported", "local_reported", "local") if b in bases or b == "local"))
        rec.update(model_artifact=r.model, sampler=sampler, latency_ms=r.latency_ms,
                   prompt_hash=p.prefix_hash, request_hash=p.request_hash, judge_outcome=j.outcome)
        if r.wait_ms > limit_ms and not rec["rejudged"] and not refocused and j.outcome in ("ok", "invalid"):
            rec["rejudged"] = 1  # judged on a stale snapshot: re-collect and judge once more
            got = snapper.collect(cur())
            if got is None:
                return
            records, g = got
            if not g.wake:
                _finish(rec, "gated_silent", "no_change", "silent", cur())
                return
            hb = _held_back(conn, records, cur(), cfg, jcfg)
            if _all_held(records, hb, rec):
                _finish(rec, "gated_silent", _held_reason(hb), "silent", cur())
                return
            continue
        # refocus needs a second request still unspent: after a stale-snapshot re-judge (2 requests) it is barred, but
        # a long pre-judge wait (rejudged set before any request) leaves it available
        if (j.outcome == "ok" and j.decision in ("offer", "question") and not refocused and requests == 1
                and remaining() > 0):
            why = _focus_block(conn, j, p.refs.get(j.item_ref), records, cur(), cfg, jcfg)
            if why:  # tick focus: the pick is cooling down / being handled -> judge once more without it
                refocused = True
                if j.item_ref not in hb and any(r in hb for r in (getattr(j, "related_refs", None) or [])):
                    why = "cites_held"  # blocked only because it cited a held record: say so, not "you messaged"
                hb = {j.item_ref: why, **hb}  # first in order: never cut by the NOT NOW cap
                rec["gate_reason"] = _gate_note(rec.get("gate_reason"), "refocus")
                continue
        break

    if j.outcome not in ("ok", "invalid"):
        _skip(rec, j.outcome, r.wait_reason or r.error, cur())
        return
    if j.outcome == "invalid":
        _finish(rec, "failed", f"invalid:{j.reason}", "failed", cur())
        return
    if j.decision == "silent":
        store.set_wake_state(conn, g.state, cur())
        _finish(rec, "model_silent", "model", "silent", cur())
        return

    rec["item_ref"] = j.item_ref
    item = p.refs[j.item_ref]
    action = _proposed(conn, rec, j, item, p, cfg=cfg, data=data, now=cur())
    shadow_mode = cfg["mode"] == "shadow"
    keys = cooldown.topic_keys(item, j.trigger, getattr(j, "related_refs", None))
    followup = cooldown.is_followup(conn, keys, cur(), shadow_mode, tdays or cooldown.DEFAULT_THREAD_DAYS)
    if action is not None and actions.already_applied(action["action_type"], action["plan"], p.refs):
        rec["action_outcome"] = "rejected:already_applied"  # S14.4: the item already has that value
        if followup:  # re-offering an action already taken since the last offer: reject the offer (spec §7)
            rec["validator_rule"] = "already_applied"
            _finish(rec, "failed", "validator:already_applied", "failed", cur())
            return
        action = None
    text = j.text
    if action is not None and action["level"] in ("practice", "ask"):
        line = (actions.practice_line if action["level"] == "practice" else actions.ask_line)(
            action["action_type"], action["plan"])
        text = actions.with_line(j.text, line)
    ask = bool(getattr(j, "ask_when", False)) and _ask_ok(conn, item, j.item_ref, shadow_mode)
    if ask:  # S14.4: "when do you think you'll get to it?" ends the text
        asked = actions.with_line(text, commitments.ASK_LINE)
        if len(asked) <= prompt.MAX_TEXT:
            text = asked
        else:
            ask = False
    vrecords = records + snapper.restricted
    v = validate.validate(text, kind=j.decision, item=item, records=vrecords,
                          home_addresses=jcfg["home_address"], employee_names=jcfg["employee_names"], lane_label=label)
    if not v.ok and text != j.text:  # an added line itself tripped a rule: keep the plain offer, drop the extras
        if action is not None:
            rec["action_outcome"] = f"rejected:validator:{v.rule}"
        action, text, ask = None, j.text, False
        v = validate.validate(text, kind=j.decision, item=item, records=vrecords,
                              home_addresses=jcfg["home_address"], employee_names=jcfg["employee_names"],
                              lane_label=label)
    if not v.ok and j.decision == "offer" and _work_offer(item):
        # R6: a WORK-lane offer whose model wording fails the validator falls back to the deterministic wordings
        # (saferender.offer_ladder: the record's own title + due / time, then the fixed pointer template variants),
        # each checked by the same validator; R6 r2: a wording already delivered today is skipped (the sender would
        # refuse it as a duplicate), and when every safe wording already went out the tick says so
        # (``fallback_duplicate``); the extras (action / ask lines) never ride on a fallback text
        def usable(s: str) -> bool:
            return len(s) <= prompt.MAX_TEXT and validate.validate(
                s, kind="offer", item=item, records=vrecords, home_addresses=jcfg["home_address"],
                employee_names=jcfg["employee_names"], lane_label=label).ok
        ladder = [(step, s) for step, s in saferender.offer_ladder(item, label, cur()) if usable(s)]
        fresh = [(step, s) for step, s in ladder if not sender.delivered_today(conn, s, cur())]
        if ladder and not fresh:   # every safe wording already went out today: skip honestly, not a silent refusal
            rec["render_from_rule"] = v.rule
            _finish(rec, "offer", "fallback_duplicate", "dropped", cur())
            return
        if fresh:
            if action is not None:
                rec["action_outcome"] = f"rejected:validator:{v.rule}"
            rec.update(render_step=fresh[0][0], render_from_rule=v.rule)   # not tick columns (no schema change)
            action, text, ask = None, fresh[0][1], False
            v = validate.Verdict(True)
    if not v.ok:
        rec["validator_rule"] = v.rule
        _finish(rec, "failed", f"validator:{v.rule}", "failed", cur())
        return
    if rec.get("render_step") is None and findings.absence_claim(j.text) and not findings.complete(findings.gaps(
            (rec.get("coverage") or {}).get("sources"), records, dropped=p.dropped)):
        # goals-ideas-v1 §7.1: a "nothing else / none / all clear" finding over a failed source, a missing body or
        # records omitted for length is unsupported -- refused like any validator rule (no send, wake not consumed)
        rec["validator_rule"] = "absence_unchecked"
        _finish(rec, "failed", "validator:absence_unchecked", "failed", cur())
        return
    flag = None if action is not None and action["level"] == "act" else steering.learned_flag(
        conn, rec.get("coverage"), cur(), dropped_by_source=p.dropped_by_source)
    if flag:  # owner-approved flag_incomplete rule: the statement says what could not be checked, or is not sent
        flagged = actions.with_line(text, flag)
        if len(flagged) > prompt.MAX_TEXT or not validate.validate(
                flagged, kind=j.decision, item=item, records=vrecords, home_addresses=jcfg["home_address"],
                employee_names=jcfg["employee_names"], lane_label=label).ok:
            store.set_wake_state(conn, g.state, cur())
            _finish(rec, j.decision, "learned_flag_unfit", "dropped", cur())
            return
        text = flagged
    store.set_wake_state(conn, g.state, cur())  # a usable judgment: eligibility consumed

    at = cur()
    time_critical = bool(j.time_critical) and not bool(item.get("intake_source"))
    reason = "held" if held() else _delivery_block(conn, j, item, p, band_name, at, cfg,
                                                   time_critical=time_critical, records=records, jcfg=jcfg)
    if reason:
        _finish(rec, j.decision, reason, "dropped", at)
        return
    # R6 r3 (review R2 finding 2, owner decision 3): iMessage only when the model SAW any WORK content -- the
    # prompt's own taint (every rendered record + learned fact, related refs included; R6 r4: and every earlier message
    # shown in YOUR EARLIER MESSAGES that was WORK or of unknown taint), or a WORK item -- also for a deterministic
    # fallback wording chosen on this call. R6 r4 (review R3 finding 1): stored with the offer's topic rows ("u"), so a
    # later prompt that replays this text knows it (``threads.collect``, ``sender.offer_taint``)
    taint = bool(p.work_taint) or item.get("lane") == "work"
    if action is not None and action["level"] == "act":  # execute first; the report (with undo) follows
        pid = acting.create_proposal(conn, offer_id=None, now=at, **_prop_kw(action))
        out = acting.request(conn, data, pid, at)
        rec["action_outcome"] = f"act:{out}"
        if out == "requested":
            _remember_topic(conn, rec, None, j, item, records, at, shadow=False, taint=taint)
        _finish(rec, j.decision, f"act_{out}", "acted" if out == "requested" else "dropped", at)
        return
    shadow = cfg["mode"] == "shadow"
    oid = store.create_offer(conn, tag=store.next_offer_tag(conn), lane=item["lane"], item_ref=j.item_ref, text=text,
                             now=at, band=band_name, candidate_id=item.get("candidate_id"), tick_id=rec["tick_id"],
                             time_critical=time_critical, expires_at=_expires(item, p.refs, at), kind=j.decision,
                             shadow=shadow, trigger=j.trigger, prompt_hash=p.prefix_hash,
                             item_source=item.get("source"), item_key=item_key(item))
    rec["offer_id"] = oid
    used = [pid for pid, refs in p.pattern_refs.items() if j.item_ref in refs] + list(item.get("pattern_ids") or [])
    if used:  # S13: the patterns this offer used, so its feedback reaches them (dream ``learn``)
        rec["patterns_used"] = patterns.link_offer(conn, oid, used)
    if action is not None:  # practice / ask: the proposal rides on this offer (S17: a reply go applies at ask)
        acting.create_proposal(conn, offer_id=oid, now=at, **_prop_kw(action))
    if j.decision == "question":
        questions.record_asked(conn, offer_id=oid, text=j.text, item_ref=j.item_ref, lane=item["lane"],
                               category=j.category, topic=j.topic, shadow=shadow, now=at)
    if shadow:
        _remember_topic(conn, rec, oid, j, item, records, at, shadow=True, followup=followup, ask=ask, taint=taint)
        _finish(rec, j.decision, "shadow_prepared", "prepared", at)
        return
    if data is None:
        _finish(rec, j.decision, "send_refused:no_data_dir", "dropped", at)
        return

    def revalidate(text: str):  # spec §6/§7: the lane validator again, immediately before the send claim
        return validate.validate(text, kind=j.decision, item=item, records=vrecords,
                                 home_addresses=jcfg["home_address"], employee_names=jcfg["employee_names"],
                                 lane_label=label)

    out = sender.deliver_offer(conn, oid, data=data, now=at, transport=transport or sender.urllib_transport,
                               revalidate=revalidate, work_taint=taint,
                               **({"channel_binding": channel_binding} if channel_binding is not None else {}))
    if out == "refused:held_work_imessage_only":
        # R6 r3 (finding 3): known not sent -- re-arm the wake gate (the state before this judgment), so the next tick
        # asks again as soon as iMessage can take it (a leave-by while its bucket lasts), not after the 3 h silence
        store.restore_wake_state(conn, snapper.prev, at)
        rec["gate_reason"] = _gate_note(rec.get("gate_reason"), "rearmed_held")
    if j.decision == "question" and out not in SEND_OUTCOMES:  # never reached the user: not an open question
        questions.discard(conn, oid)
    if out in SEND_OUTCOMES:  # it (may have) reached the user: the topic's cooldown starts
        _remember_topic(conn, rec, oid, j, item, records, at, shadow=False, followup=followup, ask=ask, taint=taint)
    reason, outcome = SEND_OUTCOMES.get(out, (f"send_{out}", "dropped"))  # refused:<why> -> send_refused:<why>
    _finish(rec, j.decision, reason, outcome, at)


def _remember_topic(conn, rec: dict, oid, j, item: dict, records: list, at: datetime, *, shadow: bool,
                    followup: bool = False, ask: bool = False, taint: bool | None = None) -> None:
    related = getattr(j, "related_refs", None)
    try:
        cooldown.record(conn, tick_id=rec["tick_id"], offer_id=oid, item=item, trigger=j.trigger, records=records,
                        now=at, shadow=shadow, related=related, work_taint=taint)
    except Exception:  # noqa: BLE001 — bookkeeping never fails a tick that already sent
        pass
    rec["followup"] = int(bool(followup))  # S14.4: counts only
    try:  # S14.4: an owed check-in on this topic is now done; an offer that asked "when" opens a commitment
        commitments.on_reached(conn, offer_id=oid, keys=cooldown.topic_keys(item, j.trigger, related), now=at,
                               shadow=shadow)
        if ask and oid is not None:
            commitments.record_asked(conn, offer_id=oid, item_ref=j.item_ref, lane=item["lane"], shadow=shadow,
                                     now=at)
    except Exception:  # noqa: BLE001
        pass


def _work_offer(item: dict) -> bool:
    """R6: a WORK-lane item no longer held to the pointer template (``validate.template_only`` is False)."""
    return item.get("lane") == "work" and not validate.template_only(item)


def _ask_ok(conn, item: dict, item_ref: str, shadow: bool) -> bool:
    """S14.4: ask "when" only about a personal / work item the user does, never WORK-lane / local_only /
    pointer_only, never on a check-in, never while the item already has a live commitment."""
    if item.get("lane") == "work" or item.get("local_only") or item.get("pointer_only"):
        return False
    if item.get("source") == commitments.SOURCE:
        return False
    try:
        return not commitments.live_for(conn, item_ref, shadow)
    except Exception:  # noqa: BLE001
        return False


def _hints(conn, records: list, now: datetime, jcfg: dict) -> list:
    """S13: the top-K active learned patterns matching these records; a pattern problem never breaks a tick."""
    k = int(jcfg.get("pattern_hints", 0))
    if k <= 0:
        return []
    try:
        return patterns.match(conn, records, now, k=k)
    except Exception:  # noqa: BLE001
        return []


def item_key(item: dict) -> str | None:
    """The item's native, content-free source key (harness seam ``export_v1_offer_items``)."""
    if item.get("source") == "calendar" and item.get("event_id"):
        return f"{item['event_id']}|{item.get('occurrence') or ''}"
    if item.get("intake_item_ref"):
        return str(item["intake_item_ref"])
    ref = str(item.get("ref") or "")
    src = str(item.get("source") or "")
    return ref.split(":", 1)[1] if ref.startswith(src + ":") and ":" in ref else (ref or None)


def _proposed(conn, rec: dict, j, item: dict, p, *, cfg: dict, data, now: datetime) -> dict | None:
    """The offer's checked proposed action (the judge's own, else a dream-connect candidate's stored one), or None.
    Sets ``rec["action_outcome"]`` to the level or ``rejected:<code>``."""
    if j.decision != "offer" or data is None:
        return None
    dream = item.get("source") == "dream_connect"
    pa = j.proposed_action
    if pa is None and dream and isinstance(item.get("proposed_action"), dict):
        pa = item["proposed_action"]
    if pa is None:
        return None
    try:
        c = acting.check_proposed(conn, pa, refs=p.refs, item=item, cfg=cfg, data=data, now=now)
    except Exception as exc:  # noqa: BLE001 — a broken action never breaks the offer
        rec["action_outcome"] = f"rejected:error:{type(exc).__name__}"
        return None
    if not c.ok:
        rec["action_outcome"] = f"rejected:{c.code}"
        return None
    rec["action_outcome"] = c.level
    return {"level": c.level, "action_type": c.action_type, "plan": c.plan, "origin_lane": c.origin_lane,
            "reason_ref": c.reason_ref, "kind": "dream_connect" if dream else "judge",
            "candidate_id": item.get("candidate_id") if dream else None, "evidence_sources": c.evidence_sources}


def _prop_kw(a: dict) -> dict:
    return {k: a[k] for k in ("kind", "action_type", "level", "plan", "origin_lane", "reason_ref", "candidate_id",
                              "evidence_sources")}


HELD_REASONS = ("handling", "muted", "acknowledged", "cooldown", "followup_cap")


def _topic_params(conn, cfg: dict, jc: dict, at: datetime) -> dict:
    """The per-topic gate parameters, one source for the delivery gate and the pre-judge hold (tick focus)."""
    ceff, _ = controls.for_conn(conn, at)  # Controls v0.1 (None = no data dir: the installed behaviour)
    return dict(shadow=cfg["mode"] == "shadow", cooldown_days=float(jc["cooldown_days"]),
                mute_days=ceff.mute_days(float(jc["mute_days"])) if ceff else float(jc["mute_days"]),
                ack_days=float(jc.get("ack_days", cooldown.DEFAULT_ACK_DAYS)),
                ack_due_nudge=bool(jc.get("ack_due_nudge", True)),
                max_followups=int(jc.get("max_followups_per_day", 0)),
                thread_days=float(jc.get("thread_days", cooldown.DEFAULT_THREAD_DAYS)))


def _handled(conn, item: dict | None, trigger, related, at: datetime) -> bool:
    try:
        return handling.active_for(conn, cooldown.topic_keys(item or {}, trigger, related), at) is not None
    except Exception:  # noqa: BLE001 — a marker problem never breaks a tick (markers only ever suppress)
        return False


def _held_back(conn, records: list, now: datetime, cfg: dict, jcfg: dict | None) -> dict:
    """Tick focus: ref -> reason for every record Ruby must not offer now (a handling marker on any of its keys, else
    its own topic's ``cooldown.block_reason`` with the delivery gate's parameters, item keys only). Read only; never
    raises ({} on error: the delivery gate still enforces everything)."""
    try:
        jc = jcfg or judge.DEFAULTS
        recs = [r for r in records or [] if isinstance(r, dict) and isinstance(r.get("ref"), str)]
        if not recs:
            return {}
        try:
            marked = handling.active(conn, now)
        except Exception:  # noqa: BLE001
            marked = {}
        params = _topic_params(conn, cfg, jc, now)
        keys_of = {r["ref"]: cooldown.topic_keys(r) for r in recs}
        every = sorted({k for ks in keys_of.values() for k in ks})
        hot: set = set()
        for i in range(0, len(every), 500):
            part = every[i:i + 500]
            hot |= {row[0] for row in conn.execute(
                f"SELECT DISTINCT topic FROM offer_topics WHERE shadow = ? AND topic IN ({','.join('?' * len(part))})",
                (int(params["shadow"]), *part))}
        out = {}
        for r in recs:
            ref, keys = r["ref"], keys_of[r["ref"]]
            if ref in out:
                continue
            if any(k in marked for k in keys):
                out[ref] = "handling"
                continue
            if not any(k in hot for k in keys):
                continue
            why = cooldown.block_reason(conn, item=r, trigger=None, records=records, now=now, related=None, **params)
            if why:
                out[ref] = why
        for ref, why in steering.learned_hold(conn, recs, now).items():  # owner-approved learned rules, in code
            out.setdefault(ref, why)
        return out
    except Exception:  # noqa: BLE001
        return {}


def _all_held(records: list, held: dict, rec: dict) -> bool:
    refs = {r.get("ref") for r in records or [] if isinstance(r, dict) and isinstance(r.get("ref"), str)}
    if held:
        rec["gate_reason"] = _gate_note(rec.get("gate_reason"), f"held_back:{len(held)}")
    return bool(refs) and refs <= set(held)


def _held_reason(hb: dict) -> str:
    """``all_held_back:<reasons>`` — e.g. ``all_held_back:cooldown`` or ``all_held_back:cooldown+handling``."""
    return "all_held_back:" + "+".join(sorted(set(hb.values())))


def _gate_note(reason, note: str) -> str:
    parts = [x for x in str(reason or "").split(",") if x and not x.startswith(note.split(":")[0])]
    return ",".join(parts + [note])


def _focus_block(conn, j, item: dict | None, records: list, at: datetime, cfg: dict, jcfg: dict | None) -> str | None:
    """The reason the delivery gate would drop this pick on its topic (handling marker / cooldown family), or None."""
    if item is None:
        return None
    related = getattr(j, "related_refs", None)
    if _handled(conn, item, j.trigger, related, at):
        return "handling"
    learned_why = _learned_block(conn, j, item, records, at)
    if learned_why:
        return learned_why
    try:
        jc = jcfg or judge.DEFAULTS
        return cooldown.block_reason(conn, item=item, trigger=j.trigger, records=records or [], now=at,
                                     related=related, **_topic_params(conn, cfg, jc, at))
    except Exception:  # noqa: BLE001 — the delivery gate decides
        return None


def _learned_block(conn, j, item: dict, records, at: datetime) -> str | None:
    """``learned:<kind>`` when an applied learned rule holds the pick or a record it cites at ``at``, else None."""
    recs = [r for r in list(records or []) + [item] if isinstance(r, dict)]
    hold = steering.learned_hold(conn, recs, at)
    for ref in [j.item_ref, *(getattr(j, "related_refs", None) or [])]:
        if ref in hold:
            return hold[ref]
    return None


def _delivery_block(conn, j, item: dict, p, band_name: str, at: datetime, cfg: dict,
                    time_critical: bool | None = None, records: list | None = None,
                    jcfg: dict | None = None) -> str | None:
    band = band_at(at)
    if band is None or band.name != band_name:
        return "band_changed"
    if to_utc(_expires(item, p.refs, at)) <= to_utc(at):
        return "expired"
    if item.get("lane") in WEEKDAY_LANES and not weekday_lane_ok(band.name):  # S14.1: §10 band rule, in code
        return "weekday_lane_off_band"
    if j.decision == "question":
        q = questions.block_reason(conn, text=j.text, item_ref=j.item_ref, category=j.category, topic=j.topic, now=at)
        if q:
            return q
    jc = jcfg or judge.DEFAULTS  # S13.1 spec §7: per-topic cooldown / feedback mute, shadow and pilot alike
    ceff, _ = controls.for_conn(conn, at)  # Controls v0.1 (None = no data dir: the installed behaviour)
    if _handled(conn, item, j.trigger, getattr(j, "related_refs", None), at):  # tick focus: the user is on it
        return "handling"
    topic = cooldown.block_reason(conn, item=item, trigger=j.trigger, records=records or [], now=at,
                                  related=getattr(j, "related_refs", None), **_topic_params(conn, cfg, jc, at))
    if topic:
        return topic
    learned_why = _learned_block(conn, j, item, records, at)  # owner-approved learned rules, shadow and pilot alike
    if learned_why:
        return learned_why
    if ceff is not None:
        block = _follow_through_block(conn, ceff, j, item, at, cfg, jc)
        if block:
            return block
    if cfg["mode"] == "shadow":
        return None
    if ceff is not None:
        gap = controls.gap_block(conn, at)
        if gap:
            return gap
    if item.get("intake_source"):
        live = item.get("intake_live")
        if live == "never":
            return "intake_live_never"
        if live == "deadline_only" and not item.get("intake_deadline"):
            return "intake_deadline_required"
    sent, last = _pilot_counts(conn, band.name, at)
    today = _live_today(conn, at)
    first_day = caps.first_day_block(cfg, at, today)
    if first_day:
        return first_day
    lim = caps.offer_limits(conn, cfg, band, at)    # R6: the Controls level governs; the ramp is the fallback
    if lim["source"] == "controls":
        sent = today                                  # the Controls day cap counts the whole local day
    cap = lim["cap"] if lim["source"] == "controls" else caps.cap_for(band, cfg["mode"], cfg["ramp"])
    if item.get("intake_source") and cap and sent == cap - 1:
        other = conn.execute("SELECT 1 FROM candidates WHERE status = 'open' AND source NOT LIKE 'ext:%' "
                             "AND (expires_at IS NULL OR expires_at > ?) LIMIT 1", (store.iso(at),)).fetchone()
        if other is not None:
            return "leftover_cap"
    ok, why = caps.send_decision(at, band, sent, last, cfg["mode"], cfg["ramp"],
                                 bool(j.time_critical) if time_critical is None else time_critical, limits=lim)
    return None if ok else why


def _busy_gate(conn, data: Path, records: list, now: datetime) -> bool:
    """Controls v0.1: note when a busy calendar event covers now (for every surface's ``global_claim``) and tell
    whether the saved busy-meeting suppression skips this check. Never raises."""
    try:
        until = controls.busy_from(records, now)
        controls.note_busy(data, until, now)
        ceff, _ = controls.for_conn(conn, now)
        return bool(ceff is not None and ceff.busy_suppression and until is not None)
    except Exception:  # noqa: BLE001 — a controls bug never breaks a tick
        return False


def _follow_through_block(conn, ceff, j, item: dict, at: datetime, cfg: dict, jc: dict) -> str | None:
    """Controls v0.1 follow-through preferences enforced in code (contract §4)."""
    ft = ceff.follow_through
    shadow = cfg["mode"] == "shadow"
    if not ft["no_reply_followup"]:
        keys = cooldown.topic_keys(item, j.trigger, getattr(j, "related_refs", None))
        if cooldown.is_followup(conn, keys, at, shadow, float(jc.get("thread_days", cooldown.DEFAULT_THREAD_DAYS))):
            return "controls_no_followup"
    if ft["one_thing"]:
        since = store.iso(to_utc(at) - controls.one_thing_window(ft))
        row = conn.execute(
            "SELECT o.id FROM offers o WHERE o.shadow = ? AND o.state IN ('send_claimed','confirmed','unconfirmed') "
            "AND o.created_at >= ? AND NOT EXISTS (SELECT 1 FROM feedback f WHERE f.offer_id = o.id) "
            "ORDER BY o.created_at DESC LIMIT 1", (1 if shadow else 0, since)).fetchone()
        if row is not None:
            return "controls_one_thing"
    return None


def _skip(rec: dict, outcome: str, why, now: datetime) -> None:
    decision = ROUTER_SKIPS.get(outcome)
    if decision:
        _finish(rec, decision, str(why or outcome), "skipped", now)
    else:   # Beta 6 model4: a Hermes route refusal keeps its content-free code
        code = f":{why}" if isinstance(why, str) and why.startswith("refused:") else ""
        _finish(rec, "failed", f"router:{outcome}{code}", "failed", now)


def lease_ttl(band_name: str, jcfg: dict, rcfg: dict, base_ttl: int = 600) -> int:
    """The tick lease must outlive the longest wait + two requests (judgment and one re-judgment)."""
    return int(base_ttl + float(jcfg["deadlines_s"][band_name]) + 2 * float(rcfg.get("total_timeout_s", 300)) + 60)
