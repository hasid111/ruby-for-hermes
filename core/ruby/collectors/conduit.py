"""Conduit SQLite collector: read-only calendar and reminders from synced iPhone store.

Reads ``$HERMES_HOME/conduit-phone.sqlite3`` (or ``cfg["db"]``) using SQLite read-only URI mode
(``?mode=ro``) so the database file is never created or modified. Emits records shaped identically
to the native ``calendar`` and ``reminders`` collectors.
"""
from __future__ import annotations

import math
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from ..schedule import TZ, to_utc
from . import base, calendar, reminders
from .todoist import in_window, parse_due

DEFAULT_DB_NAME = "conduit-phone.sqlite3"
_BUSY_TIMEOUT_S = 5.0


def resolve_db_path(cfg: dict) -> Path:
    raw = cfg.get("db")
    if raw:
        return Path(str(raw)).expanduser()
    home = os.environ.get("HERMES_HOME")
    base_dir = Path(home).expanduser() if home else Path.home() / ".hermes"
    return base_dir / DEFAULT_DB_NAME


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise base.CollectorError("missing_db")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=_BUSY_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    return conn


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt


def _parse_last_seen(raw) -> float | None:
    """Parse ``devices.last_seen`` (numeric epoch or ISO timestamp) into a comparable float."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = float(text)
        return val if math.isfinite(val) else None
    except ValueError:
        pass
    dt = _parse_iso(text)
    return dt.timestamp() if dt is not None else None


def _select_device(conn: sqlite3.Connection, cfg: dict) -> str | None:
    """Return configured ``conduit.device`` or the freshest device id from ``devices``."""
    override = cfg.get("device")
    if isinstance(override, str) and override.strip():
        return override.strip()
    try:
        rows = conn.execute("SELECT id, last_seen FROM devices").fetchall()
    except sqlite3.Error:
        return None
    best_id: str | None = None
    best_seen: float | None = None
    for row in rows:
        dev_id = row["id"]
        if not isinstance(dev_id, str) or not dev_id.strip():
            continue
        seen = _parse_last_seen(row["last_seen"])
        if seen is None:
            continue
        if best_seen is None or seen > best_seen:
            best_seen = seen
            best_id = dev_id
    return best_id


def _dedupe_by_ref(records: list[dict]) -> list[dict]:
    """Drop duplicate records by ``ref`` while preserving sort order."""
    seen: set[str] = set()
    out: list[dict] = []
    for rec in records:
        ref = rec["ref"]
        if ref in seen:
            continue
        seen.add(ref)
        out.append(rec)
    return out


def collect_calendar(cfg: dict, now: datetime) -> base.Result:
    """Collect events from Conduit's ``events`` joined with ``calendars`` in ``[now, now + horizon_h]``."""
    def body() -> base.Result:
        db_path = resolve_db_path(cfg)
        conn = _connect_ro(db_path)
        try:
            device_id = _select_device(conn, cfg)
            if device_id is not None:
                rows = conn.execute(
                    "SELECT e.id, e.title, e.start_local, e.end_local, e.all_day, e.location, "
                    "e.recurring, c.title AS calendar_title "
                    "FROM events e "
                    "LEFT JOIN calendars c ON e.calendar_id = c.id AND c.device = ? "
                    "WHERE e.device = ?",
                    (device_id, device_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT e.id, e.title, e.start_local, e.end_local, e.all_day, e.location, "
                    "e.recurring, c.title AS calendar_title "
                    "FROM events e "
                    "LEFT JOIN calendars c ON e.calendar_id = c.id"
                ).fetchall()
        finally:
            conn.close()

        win_start = to_utc(now)
        win_end = win_start + timedelta(hours=float(cfg.get("horizon_h", 24)))
        fetched = base.stamp(now)
        default_lane = cfg.get("unmapped_lane", base.STRICT_LANE)
        mapping = cfg.get("calendars") or {}
        records = []

        for row in rows:
            start_local = row["start_local"]
            dt = _parse_iso(start_local)
            if dt is None:
                continue
            start_utc = to_utc(dt)
            if not (win_start <= start_utc <= win_end):
                continue

            cal_title = row["calendar_title"]
            lane = base.resolve_lane([cal_title], mapping, default_lane)
            if lane == base.IGNORE:
                continue

            eid = str(row["id"] or "")
            occ = str(start_local or "")
            all_day = bool(row["all_day"])
            location = base.clip(row["location"])
            fields = {
                "event_id": eid,
                "occurrence": occ,
                "title": base.clip(row["title"]),
                "start": start_local,
                "end": row["end_local"],
                "all_day": all_day,
                "busy": not all_day,
                "location": location,
                "virtual": calendar.is_virtual(location),
            }
            if lane != "work":
                fields["calendar"] = base.clip(cal_title, 80)
                fields["recurring"] = bool(row["recurring"])
            records.append(base.record(lane, calendar.SOURCE, calendar.event_ref(eid, occ), fetched, **fields))

        records.sort(key=lambda r: (r["start"] or "", r["ref"]))
        records = _dedupe_by_ref(records)
        limit = int(cfg.get("limit", 300))
        records = records[:limit]
        return base.Result(records, base.coverage(calendar.SOURCE, True, None, len(records)))

    return base.guarded(calendar.SOURCE, body)


def collect_reminders(cfg: dict, now: datetime) -> base.Result:
    """Collect open reminders from Conduit's ``reminders`` table."""
    def body() -> base.Result:
        db_path = resolve_db_path(cfg)
        conn = _connect_ro(db_path)
        try:
            device_id = _select_device(conn, cfg)
            if device_id is not None:
                rows = conn.execute(
                    "SELECT r.id, r.list_id, r.title, r.due, r.due_date, r.due_utc, r.due_all_day, "
                    "c.title AS list_title "
                    "FROM reminders r "
                    "LEFT JOIN calendars c ON r.list_id = c.id AND c.device = ? "
                    "WHERE COALESCE(r.completed, 0) = 0 AND r.device = ?",
                    (device_id, device_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT r.id, r.list_id, r.title, r.due, r.due_date, r.due_utc, r.due_all_day, "
                    "c.title AS list_title "
                    "FROM reminders r "
                    "LEFT JOIN calendars c ON r.list_id = c.id "
                    "WHERE COALESCE(r.completed, 0) = 0"
                ).fetchall()
        finally:
            conn.close()

        fetched = base.stamp(now)
        default_lane = cfg.get("unmapped_lane", base.STRICT_LANE)
        mapping = cfg.get("reminders_lists") or {}
        horizon = float(cfg.get("horizon_h", 24))
        records = []

        for row in rows:
            raw_due = row["due_date"] if row["due_all_day"] and row["due_date"] else (
                row["due"] or row["due_utc"] or row["due_date"]
            )
            value, has_time = parse_due({"date": raw_due} if raw_due else None)
            if value is None:
                continue
            include, overdue = in_window(value, has_time, now, horizon)
            if not include:
                continue

            list_name = row["list_title"] or row["list_id"]
            lane = base.resolve_lane([list_name], mapping, default_lane)
            if lane == base.IGNORE:
                continue

            fields = {
                "title": base.clip(row["title"]),
                "due": value.isoformat(timespec="seconds") if has_time else value.isoformat(),
                "due_has_time": has_time,
                "overdue": overdue,
            }
            if lane != "work":
                fields["list"] = base.clip(list_name, 80)
            records.append(base.record(lane, reminders.SOURCE, f"reminder:{row['id']}", fetched, **fields))

        records.sort(key=lambda r: (r["due"], r["ref"]))
        records = _dedupe_by_ref(records)
        limit = int(cfg.get("limit", 300))
        records = records[:limit]
        return base.Result(records, base.coverage(reminders.SOURCE, True, None, len(records)))

    return base.guarded(reminders.SOURCE, body)
