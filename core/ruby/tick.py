"""One heartbeat tick (S1 skeleton). Run by the no-agent cron job ``[ruby] Tick``; stdout is always empty.

Order (each step returns after recording exactly one ``ticks`` row):
1. HOLD — checked before any mutation. Under HOLD the only write is one append-only ``held`` row,
   and only if the store already exists at the current schema; nothing is created, migrated,
   leased or rolled up.
2. Config (mode shadow|pilot, ramp) — invalid config fails closed as ``held/config_invalid``.
3. Open store (migrations); planning firewall (``ruby.planning_boundary``): a ``collectors.json`` ``firewall`` policy binds
   the store to its environment, and a bound store with no policy, another environment or a strict -> non-strict
   downgrade records ``held/firewall_<code>`` before anything else (no policy + unbound = legacy, nothing written);
   then take the single-flight ``tick`` lease (stale leases expire).
4. Band gate (``gated_off_band``), slot due (``interval_not_due``).
5. Judgment (S4, when ``collectors.json`` **and** ``router.json`` exist; ``judge.json`` optional): snapshot, wake
   gate, §8 wait-for-busy (the GPU lease is *waited on* by the router client, never an immediate skip), local
   judgment, lane validator, caps after validation; shadow offers are written ``prepared``/``shadow`` and nothing
   is sent (``ruby/judge_tick.py``); in pilot (S5) a validated offer is sent once via ``ruby/sender.py``. The tick
   lease TTL covers the band's wait deadline. Before the slot check, ``sender.sweep`` reconciles orphaned claims and
   expires lapsed offers (never re-sending); in pilot, ``safety.check_precision`` then steps down to shadow when the
   rolling precision is below 50 % over ≥ 15 labelled live offers (v0.11).
   Without ``router.json`` the S1/S2 behaviour is kept: a held Dev GPU lease file records ``lease/gpu_lease``
   (there is no model to wait for), otherwise the snapshot step (S2) records counts + coverage + hash only.
6. Only decisions that evaluated the slot (``store.CONSUMED_DECISIONS``: ran_noop, gated_silent, model_silent,
   offer, question) consume it, so a held/leased/skipped/failed tick never costs eligibility; only the *current*
   slot is ever evaluated, so missed ticks are never replayed after sleep or restart.
Then the tick lease is released; the S3 session scan runs if its own slot is due (``scan.json``,
``ruby/scan_tick.py``: separate cadence and ``scan`` lease, never changes or fails the tick row); finally
``metrics/daily.json`` is regenerated (atomic).

Beta 6 runtime6 (``ruby.provider_runtime``, docs/PROVIDER-RUNTIME.md): ``run(host=RuntimeHost(...))`` takes the
trusted in-process host the Ruby Hermes plugin builds. After the Controls tick gate and HOLD, the saved provider choices
(``providers.json``) are resolved against the host's fresh inventory. A role with nothing saved keeps its legacy path; a
selected role runs only on its chosen provider (task binding into the snapshot and planning sync, the Hermes model
router, the private channel route for judged offers); a saved role that cannot be used here (no host, missing
capability, unavailable, changed, unconfirmed, consent mismatch ...) holds the judgment as ``held`` /
``provider:<role>:<code>`` and never falls back to the legacy provider. Unreadable ``providers.json`` holds the tick
(``providers_invalid``). With any saved choice the rhythm, Day Driver and Max support steps do not run; with a saved
model the session scan does not run; with a saved channel the outage notice, Hands reports (recorded shadow) and
mission deliveries (deny-only sync) are not sent on any channel.

Env (tests/ops): RUBY_DATA, RUBY_NOW (ISO, aware), RUBY_MODE, RUBY_GPU_LEASE.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, acting, controls, digest, gpulease, intake, judge, judge_tick, paths, patterns, rhythm, rollup, safety
from .dayplan import driver as dayplan_driver
from . import planning_boundary, outage, provider_runtime, provider_setup, scan_tick, schedule, sender, snapshot, store
from . import planning_firewall as firewall
from . import router as router_mod
from .collectors import config as collectors_config

LEASE_NAME = "tick"
LEASE_TTL_S = 600


def _now() -> datetime:
    raw = os.environ.get("RUBY_NOW")
    if raw:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            raise ValueError("RUBY_NOW must carry a UTC offset")
        return dt
    return datetime.now(timezone.utc)


def _gpu_lease_held(path: Path, now: datetime) -> bool:
    """Lease file present => held, unless it is JSON with an ``expires_at`` already in the past."""
    return gpulease.held(path, now)


def _base_record(now: datetime, mode: str | None) -> dict:
    slot = schedule.slot_at(now)
    band = schedule.band_at(now)
    return {
        "tick_id": uuid.uuid4().hex,
        "started_at": store.iso(now),
        "finished_at": None,
        "local_date": schedule.to_local(now).date().isoformat(),
        "band": band.name if band else None,
        "slot_key": slot.key if slot else None,
        "mode": mode,
        "decision": None,
        "reason": None,
        "outcome": None,
        # spec §3 run-record fields; produced from S2/S4 onwards, null in S1.
        "source_freshness": None, "coverage": None, "model_artifact": None, "prompt_hash": None,
        "profile_hash": None, "sampler": None, "tokens_in": None, "tokens_out": None, "latency_ms": None,
        "ruby_version": __version__,
        "snapshot_hash": None,  # S2: normalized decision-field hash (S4 wake gate input)
        # S4 judgment run record (content-free): gate decision + reasons, §8 wait, hashes, verdict, refs.
        "gate": None, "gate_reason": None, "request_hash": None, "judge_outcome": None, "validator_rule": None,
        "item_ref": None, "offer_id": None, "wait_ms": None, "polls": None, "rejudged": None,
        "offline_retries": None, "transport_retries": None,  # S14.3 transient-offline telemetry (counts only)
        # S15a Daily Rhythm: the slot run this tick evaluated (``rhythm_runs`` holds the full run record)
        "rhythm_slot": None, "rhythm_outcome": None, "rhythm_items": None, "rhythm_silent_reason": None,
        # S16b Day Driver (shadow): counts only (``day_plans`` / ``day_events`` hold the records)
        "dayplan_plan": None, "dayplan_pings": None, "dayplan_suppressed": None, "dayplan_moves": None,
    }


def _finish(rec: dict, decision: str, reason: str, outcome: str, now: datetime) -> dict:
    rec.update(decision=decision, reason=reason, outcome=outcome, finished_at=store.iso(now))
    return rec


def _held(data: Path, rec: dict, reason: str, now: datetime) -> dict:
    _finish(rec, "held", reason, "held", now)
    conn = store.open_existing(data)
    if conn is not None:
        try:
            store.record_tick(conn, rec)
        finally:
            conn.close()
    return rec


def _snapshot_step(rec: dict, ccfg: dict, now: datetime, collectors, task_binding=None) -> None:
    """Build the snapshot and record counts + coverage only. Never raises; content never reaches the row."""
    try:
        snap = (snapshot.build(ccfg, now, collectors=collectors) if task_binding is None else
                snapshot.build(ccfg, now, collectors=collectors, task_binding=task_binding))
    except Exception:  # noqa: BLE001 — a snapshot bug must not crash the tick or consume the slot
        _finish(rec, "skipped_source", "snapshot_error", "skipped", now)
        return
    rec["coverage"] = snapshot.summary(snap)
    rec["source_freshness"] = snap["freshness"]
    if snap["skip_tick"]:
        _finish(rec, "skipped_source", snap["skip_reason"], "skipped", now)
        return
    rec["snapshot_hash"] = snap["hash"]
    _finish(rec, "ran_noop", "snapshot", "noop", now)


def lease_ttl(band_name: str | None, jcfg: dict | None, rcfg: dict | None) -> int:
    if not band_name or jcfg is None:
        return LEASE_TTL_S
    return judge_tick.lease_ttl(band_name, jcfg, rcfg or {}, base_ttl=LEASE_TTL_S)


def _make_router(data: Path, model_host=None) -> "router_mod.Router":
    rcfg = router_mod.load_config(data)  # ConfigError -> config_invalid (an invalid config; cloud needs the explicit opt-in)
    if rcfg["client"] == router_mod.HERMES_CLIENT:   # provider5: only through the host binding (no host: config_invalid)
        from . import model_binding
        return model_binding.router_factory(model_host)(data)
    lease_path = rcfg.get("gpu_lease_path") or paths.gpu_lease_path(data)
    return router_mod.Router(rcfg, gpu_lease=router_mod.file_gpu_lease(lease_path))


def _elapsed(clock, t_start: float):
    from datetime import timedelta
    return timedelta(seconds=max(0.0, clock() - t_start))


def _rhythm_step(conn, rec: dict, *, data: Path, cfg: dict, rcfg: dict, ccfg: dict, jcfg: dict, router, now: datetime,
                 collectors, intake_cfg, transport, holder: str, ttl: int, clock=None) -> None:
    """S15a: the Daily Rhythm slot due now (``ruby.rhythm``), after the interrupt step, under the same tick lease
    (renewed for one more router call). Independent of the interrupt slot; never changes the interrupt row's
    decision; a rhythm bug never fails the tick."""
    try:
        rttl = int(LEASE_TTL_S + float(rcfg["deadline_s"])
                   + 2 * float(getattr(router, "cfg", {}).get("total_timeout_s", 300)) + 60)
        store.acquire_lease(conn, LEASE_NAME, holder, max(ttl, rttl), now)
        rhythm.maybe_run(conn, rec, data=data, cfg=cfg, rcfg=rcfg, ccfg=ccfg, jcfg=jcfg, router=router, now=now,
                         collectors=collectors, intake_cfg=intake_cfg, transport=transport,
                         held=lambda: paths.hold_path(data).exists(), clock=clock)
    except Exception:  # noqa: BLE001
        pass


def _dayplan_step(conn, rec: dict, *, dpcfg: dict, rcfg: dict, ccfg: dict, jcfg: dict, router, now: datetime,
                  collectors, holder: str, ttl: int, data: Path, cfg: dict, transport) -> None:
    """S16b/S16c: the Day Driver (``ruby.dayplan``), after the interrupt and rhythm steps, under the same tick lease
    (renewed for one more router call). Shadow sends nothing; live (Ruby in pilot) sends its own ``[D…]`` messages
    under its own caps. Never changes the interrupt row's decision or the rhythm run; a day-plan bug never fails the
    tick."""
    try:
        dttl = int(LEASE_TTL_S + float(dpcfg["deadline_s"])
                   + 2 * float(getattr(router, "cfg", {}).get("total_timeout_s", 300)) + 60)
        store.acquire_lease(conn, LEASE_NAME, holder, max(ttl, dttl), now)
        dayplan_driver.step(conn, rec, dcfg=dpcfg, rcfg=rcfg, ccfg=ccfg, jcfg=jcfg, router=router, now=now,
                            collectors=collectors, data=data, cfg=cfg, transport=transport)
    except Exception:  # noqa: BLE001
        pass


def _places_step(data: Path, ccfg: dict | None, now: datetime, collectors) -> None:
    """R6 r4 (review R3 finding 2): refresh the validator's place denylist (``validate.place_denylist``)
    with a place-only calendar pass (``collectors.calendar.collect_places``: the location strings of WORK-lane events
    from 7 days back to 30 days ahead, nothing else) at most every ``validate.PLACES_REFRESH_H`` hours, after the
    tick's own steps (it never delays a judgment). A failed pass keeps the last list and is retried after
    ``validate.PLACES_RETRY_H``. Injected ``collectors`` without ``calendar_places`` (tests) = no pass."""
    from . import validate
    from .collectors import calendar as cal
    if ccfg is None or not collectors_config.enabled(ccfg, "calendar") or not validate.places_due(data, now):
        return
    if ccfg['calendar'].get('provider') == 'hermes':
        # No Apple location lookup or replacement of remembered private places.
        return
    if collectors is not None:
        fn = collectors.get("calendar_places")
        if fn is None:
            return
        fn = firewall.guard_collectors(ccfg, {"calendar_places": fn})["calendar_places"]   # injected: same gate
    else:
        from .collectors.almanac import make_runner
        alm = ccfg.get("almanac") or {}
        runner = make_runner(alm.get("app"), alm.get("bridge_dir"), json_dir=alm.get("json_dir"))

        def fn(sec, at):
            return cal.collect_places(sec, at, almanac=runner)
    timeouts = ccfg.get("timeouts_s") or {}
    tmo = float(timeouts.get("calendar", timeouts.get("default", collectors_config.DEFAULT_TIMEOUTS["calendar"])))
    res = snapshot._Job(cal.PLACES_SOURCE, fn, (snapshot._section(ccfg, "calendar", tmo), now), tmo).start().result()
    places = [r.get("place") for r in res.records if isinstance(r, dict)]
    ok = bool(res.coverage.get("ok"))
    validate.save_calendar_places(data, places, now, ok=ok or bool(places), merge=not ok,
                                  window=cal.places_window(now))


def _google_step(data: Path, rcfg: dict, now: datetime) -> None:
    """Beta 4 opt-in Google companion (``ruby.google_brief``), after every ordinary step under the same tick lease:
    the rhythm slot due now (or a safe nudge) is shown only in the owner's private terminal companion. Absent /
    disabled / delivery-off config = no read and no write. Nothing it reads or derives reaches ``rec``, the store, the
    router, the sender or a log; a companion failure never changes or fails the tick."""
    try:
        from . import google_brief
        google_brief.tick(data, now, rcfg=rcfg)
    except Exception:  # noqa: BLE001
        pass


def _support_step(conn, rec: dict, *, data: Path, cfg: dict, ccfg: dict, dpcfg: dict, collectors, now: datetime,
                  transport) -> None:
    """S18 Max support, after the Day Driver under the same tick lease: verify reset outcomes, send due follow-ups
    (deterministic: never gated on the model or on novelty; every send still passes STOP / quiet / busy / caps /
    validator), then at most one consolidated reset per day. Runs only while Ruby is in pilot AND Max support is
    active: the user's committed Ruby Controls ``support_boost`` is in force (``followups.support_window``; expiry,
    HOLD, STOP, a v1 save or the operator ``max_support.mode = off`` veto end it). Without a boost nothing new is
    sent (HOLD already returned above). A support bug never fails the tick."""
    from . import backlog, followups, validate
    if cfg.get("mode") != "pilot":
        return
    try:      # behavior-r2 recovery: committed reset requests are published (or voided) even after Max ended
        backlog.publish_pending(conn, data=data, now=now)
    except Exception:  # noqa: BLE001
        followups.event(conn, now, "support", "publish", "error")
    if not followups.active(data, now):
        try:  # waiting promises are parked visibly (deferred, max_off), never left showing a stale time
            followups.park(conn, now)
        except Exception:  # noqa: BLE001
            followups.event(conn, now, "support", "park", "error")
        return
    try:
        snap = snapshot.build(ccfg, now, collectors=collectors)
    except Exception:  # noqa: BLE001 — no snapshot: follow-ups are deferred as busy_unknown below
        snap = {"records": [], "coverage": []}
    label = ((ccfg or {}).get("lane_labels") or {}).get("work") or validate.DEFAULT_LANE_LABEL
    for name, fn in (("observe", lambda: backlog.observe(conn, data=data, snap=snap, now=now)),
                     ("followups", lambda: followups.step(conn, data=data, cfg=cfg, snap=snap, now=now,
                                                          transport=transport, label=label)),
                     ("reset", lambda: backlog.maybe_reset(conn, data=data, cfg=cfg, dcfg=dpcfg, snap=snap, now=now,
                                                           transport=transport, label=label))):
        try:
            fn()
        except Exception:  # noqa: BLE001
            try:
                followups.event(conn, now, "support", name, "error")
            except Exception:  # noqa: BLE001
                pass


def mission_sync(data: Path, now: datetime) -> dict:
    """Beta 5: the trusted Ruby-side mission bridge sync, once per tick, BEFORE the hours gate and HOLD (so it also
    runs on silent fires). Never part of the mission worker, which gets no Hands queue, issuer ledger or bridge.

    * Not enrolled (no issuer ledger under ``mission_authority``): nothing is read or created.
    * Fresh gates closed (outside the user's hours, HOLD, an unreadable STOP, a STOP at or after now, or an invalid
      Ruby config): deny-only — unpublished revocations are flushed to Hands, nothing is (re)published.
    * Gates open: ``mission_bridge.sync`` re-verifies every open offer against the current mission and policy
      (stale ones are revoked at Hands), flushes revocations and resumes accepted-but-unpublished offers by their
      original ids (the bridge itself re-checks HOLD, enrollment, production and Hands' mission areas first).

    Content-free summary; never raises (a bridge failure never fails the tick)."""
    try:
        from . import mission_bridge, mission_issuer, phone
        from .hands import authority
        state = mission_bridge.state_dir(data)
        if not mission_issuer.ledger_exists(state):
            return {"state": "absent"}
        closed = None
        if not controls.tick_gate(data, now):
            closed = "outside_hours"
        elif provider_runtime.messages_fenced(data):   # runtime6: a saved channel has no mission delivery route
            closed = "provider_messages"
        elif authority.hold_state(data, now)[0]:
            closed = "held"
        elif phone.before_stop(data, now):
            closed = "stopped"
        else:
            try:
                paths.load_config(data)
            except paths.ConfigError:
                closed = "config_invalid"
        if closed is None:
            out = mission_bridge.sync(data, now=now)
            return {"state": "synced", **{k: out.get(k) for k in ("ok", "code", "revoked", "published", "pending",
                                                                   "revocations_pending")}}
        conn = mission_issuer.open_ledger(state, create=False)
        try:
            flushed = mission_issuer.flush_revocations(conn, mission_bridge.queue_root(data))
            return {"state": "deny_only", "reason": closed, "ok": flushed,
                    "revocations_pending": mission_issuer.pending_revocations(conn)}
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — fixed code only, never data
        return {"state": "error", "code": type(exc).__name__}


def run(now: datetime | None = None, collectors: dict | None = None, scan_router=None, judge_router=None,
        clock=None, transport=None, host=None) -> dict:
    """``host``: the optional trusted in-process ``provider_runtime.RuntimeHost`` (see the module docstring)."""
    now = now or _now()
    data = paths.data_dir()
    mission_sync(data, now)
    if not controls.tick_gate(data, now):
        # Controls v4 TICK GATE (P1.4): outside the user's hours (or an hour stepped down to Off) this fire exits
        # here, before the HOLD expiry, the store, the lease or any tick row. The send floor
        # (``controls.floor_open`` in ``caps.global_claim``) is the second, independent barrier.
        return {"decision": "off_hours", "reason": "controls_hours", "outcome": "exit", "slot_key": None,
                "band": None, "started_at": None, "finished_at": None, "writes": 0}
    with controls.zone_scope(data, now):     # W2 zones: band / slot / local_date of the row on the user's zone
        rec = _base_record(now, None)

    try:  # S17: an expired phone HOLD (``pause Nh`` / ``stop today``) is lifted before the HOLD check
        from . import phone
        phone.expire_hold(data, now)
    except Exception:  # noqa: BLE001 — an unreadable HOLD stays on (fail closed)
        pass
    if paths.hold_path(data).exists():
        return _held(data, rec, "HOLD", now)
    try:
        cfg = paths.load_config(data)
        ccfg = collectors_config.load(data)  # None = no collectors configured (S1 behaviour)
        dcfg = digest.load_config(data)
        icfg = intake.load_config(data)  # absent = intake off; this lookup creates no state
        rcfg = rhythm.load_config(data)  # S15a: absent ``rhythm`` block = off (ships off)
        dpcfg = dayplan_driver.load_config(data)  # S16b: absent ``dayplan`` block = off (ships off)
        # planning firewall: intake drops are operator paths; strict refuses an undeclared one, else it is left unread
        icfg = planning_boundary.gate_intake(firewall.policy_of(ccfg) if ccfg is not None else None, icfg)
        try:   # runtime6: the saved choices against this run's fresh host inventory (never a legacy substitute)
            rt = provider_runtime.resolve(data, host, injected_router=judge_router)
        except provider_setup.SetupError:
            return _held(data, rec, "providers_invalid", now)
        # A disconnect may have published a hold after the first settings read but
        # before resolve saw the now-empty task selection. Fence that stale snapshot.
        ccfg = collectors_config.apply_task_holds(data, rt.collectors_config(ccfg))
        jcfg = None
        if ccfg is not None and (judge_router is not None or (data / router_mod.FILE_NAME).exists()
                                 or "model" in rt.saved):
            jcfg = judge.load_config(data)
            if not jcfg["enabled"]:
                jcfg = None
            elif "model" in rt.saved:
                judge_router = rt.router          # None when refused: the judgment holds, nothing else is built
            elif judge_router is None:
                judge_router = _make_router(data, getattr(host, "model", None))
    except (paths.ConfigError, collectors_config.ConfigError, judge.ConfigError, router_mod.ConfigError,
            digest.ConfigError, intake.ConfigError, rhythm.ConfigError, dayplan_driver.ConfigError,
            firewall.FirewallError):
        return _held(data, rec, "config_invalid", now)
    rec["providers"] = rt.summary()       # content-free; returned to the caller only (not a ticks column)
    rec["mode"] = cfg["mode"]
    # Controls v0.1: load the user's saved controls (or the current behaviour) and acknowledge exactly that revision
    ceff = controls.begin_tick(data, now, rec["tick_id"])
    try:
        return _run_loaded(now, data, rec, cfg, ccfg, dcfg, icfg, rcfg, dpcfg, jcfg, judge_router, collectors,
                           scan_router, clock, transport, ceff, rt)
    finally:
        controls.end_tick()


def _run_loaded(now, data, rec, cfg, ccfg, dcfg, icfg, rcfg, dpcfg, jcfg, judge_router, collectors, scan_router,
                clock, transport, ceff, rt=None) -> dict:
    rt = rt or provider_runtime.Runtime()
    clock = clock or time.monotonic
    t_start = clock()

    conn = store.open_store(data)
    try:  # planning firewall: pin the store to the policy's environment; a bound store never runs on a downgrade
        planning_boundary.bind(conn, firewall.policy_of(ccfg) if ccfg is not None else None, now)
    except firewall.FirewallError as exc:
        store.record_tick(conn, _finish(rec, "held", f"firewall_{exc.code}", "held", now))
        conn.close()
        return rec
    holder = f"{socket.gethostname()}:{os.getpid()}:{rec['tick_id']}"
    ttl = lease_ttl(rec["band"], jcfg, getattr(judge_router, "cfg", None))
    try:
        if not store.acquire_lease(conn, LEASE_NAME, holder, ttl, now):
            store.record_tick(conn, _finish(rec, "lease", "tick_in_flight", "skipped", now))
            return rec
        try:
            try:  # S5: reconcile claims/expiry first; never re-sends anything
                sender.sweep(conn, now)
            except Exception:  # noqa: BLE001
                pass
            try:  # imsg: read-only reconciliation + adoption of late iMessage results; never sends
                sender.reconcile_imsg(conn, data, now)
            except Exception:  # noqa: BLE001
                pass
            if cfg["mode"] == "pilot":  # v0.11: automatic step-down on rolling precision (spec §9)
                try:
                    if safety.check_precision(conn, data, cfg, now)["action"] == "step_down":
                        cfg = paths.load_config(data)
                        rec["mode"] = cfg["mode"]
                except Exception:  # noqa: BLE001 — a failed check never blocks the tick; the next tick retries
                    pass
            try:  # S10: hands responses, act-level reports, ask expiry, automatic level-down
                # runtime6: with a saved channel a due report has no route: it is recorded shadow, never sent
                acfg = {**cfg, "mode": "shadow"} if rt.messages_fenced and cfg["mode"] == "pilot" else cfg
                acting.collect(conn, data, acfg, now, transport=transport)
                cfg = paths.load_config(data)  # a violation may have switched to shadow
                rec["mode"] = cfg["mode"]
            except Exception:  # noqa: BLE001 — acting never blocks a tick
                pass
            try:  # S13: shipped pattern packs (ruby/packs/*.json) are imported once each, re-validated
                patterns.ensure_packs(conn, now)
            except Exception:  # noqa: BLE001 — patterns never block a tick
                pass
            if paths.hold_path(data).exists():  # a hands violation during collect: stop here, like a HOLD tick
                _finish(rec, "held", "HOLD", "held", now)
                store.record_tick(conn, rec)
                return rec
            band_now = schedule.band_at(now)
            slot = schedule.slot_at(now, ceff.interval(band_now.name) if band_now else None)
            rec["slot_key"] = slot.key if slot else None
            dnd = ceff.dnd_active
            if icfg is not None:
                try:
                    intake.ingest(data, conn, now, config=icfg)
                except Exception as exc:  # noqa: BLE001 — do not judge a partially ingested external snapshot
                    _finish(rec, "failed", f"intake:{type(exc).__name__}", "failed", now)
                    store.record_tick(conn, rec)
                    return rec
            if slot is None:
                _finish(rec, "gated_off_band", "overnight", "silent", now)
            elif dnd:  # Controls v0.1: user DND = no check at all (slot not consumed); sends refused at global_claim
                _finish(rec, "gated_off_band", "controls_dnd", "silent", now)
            elif store.slot_ran(conn, slot.key):
                _finish(rec, "interval_not_due", "slot_already_ran", "silent", now)
            elif jcfg is not None and rt.judgment_refusal(cfg["mode"]):
                _finish(rec, "held", rt.judgment_refusal(cfg["mode"]), "held", now)   # runtime6: never legacy
            elif jcfg is not None:
                try:
                    judge_tick.run(conn, rec, cfg=cfg, ccfg=ccfg, jcfg=jcfg, router=judge_router, now=now,
                                   collectors=collectors, clock=clock,
                                   held=lambda: paths.hold_path(data).exists(), data=data, transport=transport,
                                   capture=dcfg["capture_snapshots"], intake_cfg=icfg,
                                   **({"task_binding": rt.task_binding} if rt.task_binding is not None else {}),
                                   **({"channel_binding": rt.channel_route} if rt.channel_route is not None else {}))
                except Exception as exc:  # noqa: BLE001 — a judgment bug must not crash the tick
                    _finish(rec, "failed", f"error:{type(exc).__name__}", "failed", now)
            elif _gpu_lease_held(paths.gpu_lease_path(data), now):
                _finish(rec, "lease", "gpu_lease", "skipped", now)
            elif ccfg is None:
                _finish(rec, "ran_noop", "s1_skeleton", "noop", now)
            elif rt.snapshot_refusal():
                _finish(rec, "held", rt.snapshot_refusal(), "held", now)
            else:
                _snapshot_step(rec, ccfg, now, collectors, rt.task_binding)
            secondary = not rt.secondary_fenced      # runtime6: not wired to saved choices -> not run with any
            if secondary and slot is not None and not dnd and jcfg is not None and rcfg["mode"] != "off":
                _rhythm_step(conn, rec, data=data, cfg=cfg, rcfg=rcfg, ccfg=ccfg, jcfg=jcfg, router=judge_router,
                             now=now + _elapsed(clock, t_start), collectors=collectors, intake_cfg=icfg,
                             transport=transport, holder=holder, ttl=ttl, clock=clock)
            if secondary and slot is not None and not dnd and jcfg is not None and dpcfg["mode"] != "off":
                _dayplan_step(conn, rec, dpcfg=dpcfg, rcfg=rcfg, ccfg=ccfg, jcfg=jcfg, router=judge_router,
                              now=now + _elapsed(clock, t_start), collectors=collectors, holder=holder, ttl=ttl,
                              data=data, cfg=cfg, transport=transport)
            if secondary and slot is not None and not dnd and ccfg is not None:
                _support_step(conn, rec, data=data, cfg=cfg, ccfg=ccfg, dpcfg=dpcfg, collectors=collectors,
                              now=now + _elapsed(clock, t_start), transport=transport)
            if slot is not None and ccfg is not None:
                try:  # R6 r4: the place denylist (WORK calendar places beyond the snapshot window); never fails a tick
                    _places_step(data, ccfg, now + _elapsed(clock, t_start), collectors)
                except Exception:  # noqa: BLE001
                    pass
            if jcfg is not None:  # sustained model outage: status + at most one gated notice; never changes rec
                outage.step(conn, rec, data=data, cfg=cfg, now=now + _elapsed(clock, t_start), transport=transport,
                            open_slot=slot is not None and not dnd and not rt.messages_fenced)
            store.record_tick(conn, rec)
            from . import planning_gaps
            planning_gaps.step(conn, rec, data=data, ccfg=ccfg, now=now)
            if slot is not None and not dnd:  # Beta 4: opt-in Google companion; never changes or stores into rec
                _google_step(data, rcfg, now + _elapsed(clock, t_start))
        finally:
            store.release_lease(conn, LEASE_NAME, holder)
        # S3: the session scan has its own cadence and lease; it never changes or fails the tick row.
        if "model" not in rt.saved:   # runtime6: the scan builds its own legacy router; a saved model never runs it
            try:
                scan_tick.maybe_run(conn, data, now, router=scan_router)
            except Exception:  # noqa: BLE001
                pass
        rollup.write_atomic(paths.metrics_path(data), rollup.build(conn, now, cfg, hold=False, jcfg=jcfg))
    finally:
        conn.close()
    return rec


def main() -> int:
    run()
    return 0  # silent: never print; errors raise -> non-zero exit -> cron failure alert


if __name__ == "__main__":
    sys.exit(main())
