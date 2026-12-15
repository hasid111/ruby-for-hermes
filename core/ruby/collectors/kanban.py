"""Read-only Hermes Kanban SQLite collector.

Reads the Hermes Kanban board (``$HERMES_HOME/kanban.db`` or configured/env/named board)
using SQLite read-only URI mode (``?mode=ro``) and ``PRAGMA query_only = ON`` so the
database file is never created or modified.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from ..schedule import TZ, to_utc
from . import base

SOURCE = "kanban"
KNOWN_STATUSES = ("triage", "todo", "scheduled", "ready", "running", "blocked", "review", "done", "archived")
DEFAULT_STATUSES = ("triage", "todo", "scheduled", "ready", "running", "blocked", "review")
_BUSY_TIMEOUT_S = 5.0
_DEFAULT_STALE_H = 72
_DEFAULT_LIMIT = 50
_DEFAULT_BODY_CHARS = 1200


def resolve_db_path(cfg: dict, env: Mapping[str, str] | None = None) -> Path:
    """Resolve the Kanban SQLite path: ``cfg['db']`` -> ``cfg['board']`` -> Hermes env/symlink/default."""
    env = os.environ if env is None else env
    raw_db = cfg.get("db")
    if isinstance(raw_db, str) and raw_db.strip():
        return Path(raw_db.strip()).expanduser()
    home = env.get("HERMES_HOME")
    root = Path(home).expanduser() if home else Path.home() / ".hermes"
    raw_board = cfg.get("board")
    if isinstance(raw_board, str) and raw_board.strip():
        return root / "kanban" / "boards" / raw_board.strip() / "kanban.db"
    env_db = env.get("HERMES_KANBAN_DB")
    if isinstance(env_db, str) and env_db.strip():
        return Path(env_db.strip()).expanduser()
    env_board = env.get("HERMES_KANBAN_BOARD")
    if isinstance(env_board, str) and env_board.strip():
        return root / "kanban" / "boards" / env_board.strip() / "kanban.db"
    current = root / "kanban" / "current"
    if current.exists():
        return current / "kanban.db" if current.is_dir() else current
    return root / "kanban.db"


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise base.CollectorError("missing_db")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=_BUSY_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _parse_ts(raw) -> datetime | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val):
            return None
        try:
            return datetime.fromtimestamp(val, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        val = None
    if val is not None:
        if not math.isfinite(val):
            return None
        try:
            return datetime.fromtimestamp(val, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=TZ)


def _format_ts(raw) -> str | None:
    dt = _parse_ts(raw)
    return base.local_iso(dt) if dt is not None else None


def _table_cols(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _blocked_reason_from_event(payload) -> str | None:
    if not payload:
        return None
    try:
        data = json.loads(payload) if isinstance(payload, str) else payload
    except (TypeError, ValueError):
        return None
    if isinstance(data, dict):
        reason = data.get("reason")
        if isinstance(reason, str) and reason.strip():
            return reason.strip()
    return None


def _resolve_task_lane(assignee: str | None, project_id: str | None, cfg: dict) -> str:
    default_lane = cfg.get("lane", "personal")
    lane = base.resolve_lane([assignee], cfg.get("assignees") or {}, "")
    if lane:
        return lane
    return base.resolve_lane([project_id], cfg.get("projects") or {}, default_lane)


def collect(cfg: dict, now: datetime, *, env: Mapping[str, str] | None = None) -> base.Result:
    """Collect active tasks from the Hermes Kanban SQLite database."""
    def body() -> base.Result:
        statuses = list(cfg.get("statuses") if cfg.get("statuses") is not None else DEFAULT_STATUSES)
        limit = int(cfg.get("limit", _DEFAULT_LIMIT))
        if not statuses or limit <= 0:
            # Still verify DB readability? Only if configured, or return empty?
            # Verify connection so missing_db/broken schema is still surfaced.
            conn = _connect_ro(resolve_db_path(cfg, env))
            conn.close()
            return base.Result([], base.coverage(SOURCE, True, None, 0))

        conn = _connect_ro(resolve_db_path(cfg, env))
        try:
            task_cols = _table_cols(conn, "tasks")
            select_cols = ["id", "title", "body", "assignee", "status", "priority",
                           "created_at", "started_at", "project_id"]
            has_failure_err = "last_failure_error" in task_cols
            has_block_kind = "block_kind" in task_cols
            if has_failure_err:
                select_cols.append("last_failure_error")
            if has_block_kind:
                select_cols.append("block_kind")

            placeholders = ", ".join("?" for _ in statuses)
            sql = (
                f"SELECT {', '.join(select_cols)} FROM tasks "
                f"WHERE status IN ({placeholders}) "
                f"ORDER BY COALESCE(priority, 0) DESC, created_at ASC LIMIT ?"
            )
            rows = conn.execute(sql, [*statuses, limit]).fetchall()
            if not rows:
                return base.Result([], base.coverage(SOURCE, True, None, 0))

            task_ids = [r["id"] for r in rows]
            id_ph = ", ".join("?" for _ in task_ids)

            last_activity_map: dict[str, object] = {}
            for er in conn.execute(
                f"SELECT task_id, MAX(created_at) AS last_ts FROM task_events "
                f"WHERE task_id IN ({id_ph}) GROUP BY task_id",
                task_ids,
            ).fetchall():
                last_activity_map[er["task_id"]] = er["last_ts"]

            run_cols = _table_cols(conn, "task_runs")
            order_col = "COALESCE(started_at, 0) DESC, id DESC" if "started_at" in run_cols else "id DESC"
            run_profile_map: dict[str, str | None] = {}
            for rr in conn.execute(
                f"SELECT task_id, profile FROM task_runs "
                f"WHERE task_id IN ({id_ph}) AND status = 'running' ORDER BY {order_col}",
                task_ids,
            ).fetchall():
                if rr["task_id"] not in run_profile_map:
                    run_profile_map[rr["task_id"]] = rr["profile"]

            blocked_ids = [r["id"] for r in rows if r["status"] == "blocked"]
            blocked_reason_map: dict[str, str] = {}
            if blocked_ids:
                b_ph = ", ".join("?" for _ in blocked_ids)
                for br in conn.execute(
                    f"SELECT task_id, payload FROM task_events "
                    f"WHERE task_id IN ({b_ph}) AND kind = 'blocked' ORDER BY created_at DESC, id DESC",
                    blocked_ids,
                ).fetchall():
                    if br["task_id"] in blocked_reason_map:
                        continue
                    reason = _blocked_reason_from_event(br["payload"])
                    if reason:
                        blocked_reason_map[br["task_id"]] = reason

            fetched = base.stamp(now)
            now_utc = to_utc(now)
            stale_s = float(cfg.get("stale_h", _DEFAULT_STALE_H)) * 3600.0
            include_body = bool(cfg.get("include_body", False))
            body_chars = int(cfg.get("body_chars", _DEFAULT_BODY_CHARS))

            records = []
            for row in rows:
                lane = _resolve_task_lane(row["assignee"], row["project_id"], cfg)
                if lane == base.IGNORE:
                    continue
                tid = row["id"]
                status = row["status"]
                last_raw = last_activity_map.get(tid)
                last_dt = _parse_ts(last_raw)
                stale = bool(last_dt is not None and (now_utc - to_utc(last_dt)).total_seconds() > stale_s)
                is_blocked = status == "blocked"
                blocked_reason = None
                if is_blocked:
                    blocked_reason = blocked_reason_map.get(tid)
                    if not blocked_reason and has_failure_err and row["last_failure_error"]:
                        blocked_reason = row["last_failure_error"]
                    if not blocked_reason and has_block_kind and row["block_kind"]:
                        blocked_reason = row["block_kind"]

                fields = {
                    "title": base.clip(row["title"]),
                    "status": status,
                    "priority": row["priority"] if row["priority"] is not None else 0,
                    "assignee": base.clip(row["assignee"], 80),
                    "project_id": base.clip(row["project_id"], 80),
                    "created_at": _format_ts(row["created_at"]),
                    "started_at": _format_ts(row["started_at"]),
                    "last_activity": base.local_iso(last_dt) if last_dt is not None else None,
                    "stale": stale,
                    "run_profile": base.clip(run_profile_map.get(tid), 80),
                    "blocked": is_blocked,
                    "blocked_reason": base.clip(blocked_reason) if is_blocked and blocked_reason else None,
                    "untrusted_content": True,
                    "kind": "task",
                }
                if include_body:
                    fields["body"] = base.clip(row["body"], body_chars) if body_chars > 0 else ""
                records.append(base.record(lane, SOURCE, f"kanban:{tid}", fetched, **fields))
            return base.Result(records, base.coverage(SOURCE, True, None, len(records)))
        finally:
            conn.close()

    return base.guarded(SOURCE, body)
