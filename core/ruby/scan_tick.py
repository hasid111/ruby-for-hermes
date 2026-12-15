"""Session-scan run (S3) on its own cadence, invoked from the tick after the tick row is written.

``scan.json`` (``ruby-scan/v1``) enables it and sets local scan times (default 09:00 and 18:00). The first tick at
or after a scan time runs the scan for that slot under its own ``scan`` lease, separate from the judgment tick.
A slot is consumed by an ``ok``/``partial`` run; failures (router offline/busy, invalid output) retry on later
ticks up to ``max_attempts_per_slot``. Missed slots are never replayed: only the latest slot of today counts.

``wait_deadline_s`` (default 1200) is the whole scan's model budget: router waits share it, and no new batch
starts once it is spent (the rest stays above the watermark for the next slot), so a scan ends within the
budget plus one in-flight request (``total_timeout_s``) — before the next 30-min tick fire by default.

The model is the router only (``router.json``); a missing or invalid router config is recorded as
``config_invalid`` and nothing is scanned. A cloud endpoint is used only under the explicit ``cloud`` opt-in.
Every run writes one ``scans`` row with counts, tokens, latency, wait
time and resolved model — never excerpt or memory text. No judgment, no sends.

S6: after an ``ok``/``partial`` scan, and only when ``asks.json`` enables it, ``asks.maybe_ask`` may send one
look-up-only ask for one ambiguous candidate (spec §7b) under the same ``scan`` lease. An asks problem never fails
the scan row.
"""
from __future__ import annotations

import os
import socket
import time
import uuid
from datetime import datetime
from pathlib import Path

from . import __version__, asks, extract, learned, paths, router as router_mod, scanner, store
from .collectors import config as collectors_config
from .schedule import to_local

LEASE_NAME = "scan"
DONE_OUTCOMES = ("ok", "partial")


def _local_date(now: datetime) -> str:
    return to_local(now).date().isoformat()


def current_slot(cfg: dict, now: datetime) -> str | None:
    local = to_local(now)
    hhmm = local.strftime("%H:%M")
    past = [t for t in cfg["times"] if t <= hhmm]
    return f"{local.date().isoformat()}T{past[-1]}" if past else None


def _base(now: datetime, slot_key: str | None) -> dict:
    return {"scan_id": uuid.uuid4().hex, "started_at": store.iso(now), "finished_at": None,
            "local_date": _local_date(now), "slot_key": slot_key, "outcome": None, "error": None, "stores": None,
            "memory": None, "candidates_added": 0, "facts_added": 0, "failures": 0, "invalid_outputs": 0,
            "tokens_in": 0, "tokens_out": 0, "latency_ms": 0, "wait_ms": 0, "model": None, "sampler": None,
            "ruby_version": __version__}


def _account(rec: dict, results: list) -> None:
    for r in results:
        rec["tokens_in"] += r.tokens_in or 0
        rec["tokens_out"] += r.tokens_out or 0
        rec["latency_ms"] += r.latency_ms or 0
        rec["wait_ms"] += r.wait_ms or 0
        if r.model:
            rec["model"] = r.model
        if r.sampler:
            rec["sampler"] = r.sampler


def run_scan(conn, cfg: dict, router, now: datetime, *, slot_key: str | None = None, clock=time.monotonic) -> dict:
    """Scan every configured store, then ingest memory; record one ``scans`` row; return the summary."""
    rec = _base(now, slot_key)
    end = clock() + cfg["wait_deadline_s"]

    def remaining() -> float:
        return end - clock()

    budget = scanner.Budget(cfg["caps"]["scan_chars"])
    stores: dict[str, dict] = {}
    stop = None
    first_failure = None
    for s in cfg["stores"]:
        if stop:
            stores[s["profile"]] = {"error": None, "skipped": stop}
            continue
        summary, results = extract.run_store(conn, s, cfg, router, now, remaining_s=remaining, budget=budget,
                                             scan_id=rec["scan_id"])
        _account(rec, results)
        stores[s["profile"]] = summary
        rec["candidates_added"] += summary["candidates_added"]
        rec["facts_added"] += summary["facts_added"]
        rec["invalid_outputs"] += summary["invalid_outputs"]
        if summary["router_outcome"]:
            rec["failures"] += 1
            first_failure = first_failure or summary["router_outcome"]
            if summary["router_outcome"] in extract.STOP_OUTCOMES:
                stop = summary["router_outcome"]
    memory = {"outcome": "skipped" if stop else "ok"}
    if not stop and cfg["memory"]["enabled"]:
        memory = learned.ingest_memories(conn, cfg, router, now, deadline_s=max(0.0, remaining()),
                                         remaining_s=remaining)
        _account(rec, memory.pop("results"))
        rec["facts_added"] += memory["facts_added"]
        rec["invalid_outputs"] += memory["invalid_outputs"]
        rec["failures"] += memory["failures"]
        if memory["failures"]:
            first_failure = first_failure or ("invalid_output" if memory["invalid_outputs"] else memory["outcome"])
    if first_failure:
        outcome = "failed" if first_failure == "invalid_output" else first_failure
    elif any(v.get("error") not in (None, "missing") for v in stores.values()):
        outcome = "partial"
    else:
        outcome = "ok"
    rec.update(outcome=outcome, stores=stores, memory=memory, finished_at=store.iso(now))
    store.record_scan(conn, rec)
    return {**rec, "stores": stores, "memory": memory}


def _record(conn, now: datetime, slot_key: str | None, outcome: str, error: str | None) -> None:
    rec = _base(now, slot_key)
    rec.update(outcome=outcome, error=error, finished_at=store.iso(now))
    store.record_scan(conn, rec)


def load_config(data_dir):
    """``scan.json`` (``None`` when absent). With ``memory.notes`` on, the parsed ``collectors.json`` is attached as
    ``notes_collectors`` so the memory pass reads the same notes sources (an absent or invalid collectors file
    means no notes; it never fails the scan). Raises ``scanner.ConfigError``."""
    cfg = scanner.load(data_dir)
    if cfg is not None and cfg["memory"].get("notes"):
        try:
            cfg["notes_collectors"] = collectors_config.load(Path(data_dir))
        except collectors_config.ConfigError:
            cfg["notes_collectors"] = None
    return cfg


def maybe_run(conn, data_dir, now: datetime, router=None) -> dict | None:
    """Run the scan if a slot is due. Never raises (a scan problem must not break the tick)."""
    try:
        cfg = load_config(data_dir)
    except scanner.ConfigError:
        key = f"{_local_date(now)}T--:--"
        if conn.execute("SELECT 1 FROM scans WHERE slot_key = ?", (key,)).fetchone() is None:
            _record(conn, now, key, "config_invalid", "scan_config")
        return None
    if cfg is None or not cfg["enabled"]:
        return None
    slot = current_slot(cfg, now)
    if slot is None:
        return None
    rows = conn.execute("SELECT outcome FROM scans WHERE slot_key = ?", (slot,)).fetchall()
    if any(r["outcome"] in DONE_OUTCOMES for r in rows) or len(rows) >= cfg["max_attempts_per_slot"]:
        return None
    if router is None:
        try:
            rcfg = router_mod.load_config(data_dir)
            lease_path = rcfg.get("gpu_lease_path") or paths.gpu_lease_path(data_dir)
            router = router_mod.Router(rcfg, gpu_lease=router_mod.file_gpu_lease(lease_path))
        except router_mod.ConfigError:
            _record(conn, now, slot, "config_invalid", "router_config")
            return None
    holder = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    ttl = int(cfg["wait_deadline_s"] + 3600)
    if not store.acquire_lease(conn, LEASE_NAME, holder, ttl, now):
        return None
    try:
        # A competing scan can finish between the cheap precheck and lease acquisition.
        rows = conn.execute("SELECT outcome FROM scans WHERE slot_key = ?", (slot,)).fetchall()
        if any(r["outcome"] in DONE_OUTCOMES for r in rows) or len(rows) >= cfg["max_attempts_per_slot"]:
            return None
        out = run_scan(conn, cfg, router, now, slot_key=slot)
    except Exception as exc:  # noqa: BLE001
        _record(conn, now, slot, "error", type(exc).__name__)
        return None
    else:
        if out["outcome"] in DONE_OUTCOMES:
            try:
                acfg = asks.load(data_dir)
                if acfg is not None:
                    out["ask"] = asks.maybe_ask(conn, acfg, router, now)
            except Exception as exc:  # noqa: BLE001 — an ask problem must never fail the scan
                out["ask"] = {"status": "error", "reason": type(exc).__name__}
        return out
    finally:
        store.release_lease(conn, LEASE_NAME, holder)


def recover_sessions(conn, data_dir, *, slot: str):
    """Explicit operator session-only recovery; never called by the scheduled tick."""
    from .scan_recovery import recover_sessions as recover
    return recover(conn, data_dir, slot=slot)
