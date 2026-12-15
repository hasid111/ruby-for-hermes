"""Tests for the read-only Hermes Kanban SQLite collector, config validation, and snapshot wiring."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from collector_helpers import NOW
from ruby import snapshot
from ruby.collectors import base, config as ccfg, kanban

SCHEMA_SQL = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT,
    assignee TEXT,
    status TEXT NOT NULL,
    priority INTEGER DEFAULT 0,
    created_by TEXT,
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    completed_at INTEGER,
    workspace_kind TEXT NOT NULL DEFAULT 'scratch',
    workspace_path TEXT,
    branch_name TEXT,
    project_id TEXT
);
CREATE TABLE task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    run_id INTEGER,
    kind TEXT NOT NULL,
    payload TEXT,
    created_at INTEGER NOT NULL
);
CREATE TABLE task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    profile TEXT,
    step_key TEXT,
    status TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    ended_at INTEGER,
    outcome TEXT
);
CREATE TABLE task_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    author TEXT,
    body TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE task_links (
    parent_id TEXT NOT NULL,
    child_id TEXT NOT NULL,
    PRIMARY KEY (parent_id, child_id)
);
"""


def _init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA_SQL)
    return conn


def _cfg(**over) -> dict:
    return ccfg.parse({"schema": ccfg.SCHEMA, "kanban": over})["kanban"]


def test_selection_ordering_limit_and_fields(tmp_path):
    db = tmp_path / "kanban.db"
    conn = _init_db(db)
    now_ts = int(NOW.timestamp())
    with conn:
        # Done and archived must be excluded by default.
        conn.execute(
            "INSERT INTO tasks (id, title, body, assignee, status, priority, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t_done", "Done task", "secret body", "a", "done", 10, now_ts - 100),
        )
        conn.execute(
            "INSERT INTO tasks (id, title, body, assignee, status, priority, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t_arch", "Archived task", "secret body", "a", "archived", 10, now_ts - 100),
        )
        # Active tasks: priority desc, then created_at asc.
        conn.execute(
            "INSERT INTO tasks (id, title, body, assignee, status, priority, created_at, started_at, project_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("t_low", "Low priority", "body low", "alice", "todo", 1, now_ts - 500, None, "proj1"),
        )
        conn.execute(
            "INSERT INTO tasks (id, title, body, assignee, status, priority, created_at, started_at, project_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("t_hi_newer", "High newer", "body hi newer", "bob", "ready", 5, now_ts - 200, None, "proj2"),
        )
        conn.execute(
            "INSERT INTO tasks (id, title, body, assignee, status, priority, created_at, started_at, project_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("t_hi_older", "High older", "body hi older", "alice", "running", 5, now_ts - 400, now_ts - 300, "proj1"),
        )
        conn.execute(
            "INSERT INTO tasks (id, title, body, assignee, status, priority, created_at, project_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("t_blocked", "Blocked task", "body blk", "alice", "blocked", 3, now_ts - 300, "proj1"),
        )
        conn.execute(
            "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
            ("t_blocked", "blocked", json.dumps({"reason": "waiting on API key"}), now_ts - 120),
        )
    conn.close()

    res = kanban.collect(_cfg(db=str(db), limit=3), NOW)
    assert res.coverage == {"source": "kanban", "ok": True, "error": None, "n": 3}
    # Expected order: t_hi_older (p=5, -400), t_hi_newer (p=5, -200), t_blocked (p=3, -300); t_low dropped by limit=3.
    assert [r["ref"] for r in res.records] == ["kanban:t_hi_older", "kanban:t_hi_newer", "kanban:t_blocked"]

    r0 = res.records[0]
    assert r0["source"] == "kanban"
    assert r0["kind"] == "task"
    assert r0["untrusted_content"] is True
    assert r0["status"] == "running"
    assert r0["priority"] == 5
    assert r0["blocked"] is False
    assert r0["blocked_reason"] is None
    assert "body" not in r0

    r_blk = res.records[2]
    assert r_blk["blocked"] is True
    assert r_blk["blocked_reason"] == "waiting on API key"


def test_stale_and_run_profile(tmp_path):
    db = tmp_path / "kanban.db"
    conn = _init_db(db)
    now_ts = int(NOW.timestamp())
    with conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, priority, created_at) VALUES (?, ?, ?, ?, ?)",
            ("t_stale", "Stale task", "running", 2, now_ts - 100 * 3600),
        )
        conn.execute(
            "INSERT INTO tasks (id, title, status, priority, created_at) VALUES (?, ?, ?, ?, ?)",
            ("t_fresh", "Fresh task", "running", 1, now_ts - 100 * 3600),
        )
        # Old event + newer event for t_fresh; only old events for t_stale.
        conn.execute(
            "INSERT INTO task_events (task_id, kind, created_at) VALUES (?, ?, ?)",
            ("t_stale", "heartbeat", now_ts - 80 * 3600),
        )
        conn.execute(
            "INSERT INTO task_events (task_id, kind, created_at) VALUES (?, ?, ?)",
            ("t_fresh", "created", now_ts - 90 * 3600),
        )
        conn.execute(
            "INSERT INTO task_events (task_id, kind, created_at) VALUES (?, ?, ?)",
            ("t_fresh", "heartbeat", now_ts - 2 * 3600),
        )
        # Completed run and running runs -> newest running profile wins.
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, started_at) VALUES (?, ?, ?, ?)",
            ("t_fresh", "old-profile", "running", now_ts - 500),
        )
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, started_at) VALUES (?, ?, ?, ?)",
            ("t_fresh", "active-profile", "running", now_ts - 100),
        )
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, started_at) VALUES (?, ?, ?, ?)",
            ("t_fresh", "done-profile", "completed", now_ts - 50),
        )
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, started_at) VALUES (?, ?, ?, ?)",
            ("t_stale", "ended-profile", "completed", now_ts - 10),
        )
    conn.close()

    res = kanban.collect(_cfg(db=str(db), stale_h=72), NOW)
    by_ref = {r["ref"]: r for r in res.records}
    assert by_ref["kanban:t_stale"]["stale"] is True
    assert by_ref["kanban:t_stale"]["run_profile"] is None
    assert by_ref["kanban:t_fresh"]["stale"] is False
    assert by_ref["kanban:t_fresh"]["run_profile"] == "active-profile"
    assert by_ref["kanban:t_fresh"]["last_activity"] is not None


def test_lane_mapping_and_ignore(tmp_path):
    db = tmp_path / "kanban.db"
    conn = _init_db(db)
    now_ts = int(NOW.timestamp())
    with conn:
        for tid, assignee, proj in [
            ("t_by_assignee", "Ruby", "p_other"),
            ("t_by_project", "someone", "ClientX"),
            ("t_ignored_assignee", "SpamBot", "ClientX"),
            ("t_ignored_proj", "other", "Noise"),
            ("t_default", "other", "unmapped"),
        ]:
            conn.execute(
                "INSERT INTO tasks (id, title, assignee, status, priority, created_at, project_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tid, tid, assignee, "todo", 0, now_ts, proj),
            )
    conn.close()

    cfg = _cfg(
        db=str(db),
        lane="work",
        assignees={"ruby": "personal", "spambot": "ignore"},
        projects={"clientx": "business", "noise": "ignore"},
    )
    res = kanban.collect(cfg, NOW)
    lanes = {r["ref"]: r["lane"] for r in res.records}
    assert lanes == {
        "kanban:t_by_assignee": "personal",
        "kanban:t_by_project": "business",
        "kanban:t_default": "work",
    }


def test_include_body_and_clipping(tmp_path):
    db = tmp_path / "kanban.db"
    conn = _init_db(db)
    now_ts = int(NOW.timestamp())
    long_body = "x" * 100
    with conn:
        conn.execute(
            "INSERT INTO tasks (id, title, body, status, priority, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("t1", "Task 1", long_body, "todo", 0, now_ts),
        )
    conn.close()

    res_no_body = kanban.collect(_cfg(db=str(db), include_body=False), NOW)
    assert "body" not in res_no_body.records[0]
    assert long_body not in json.dumps(res_no_body.records[0])

    res_with_body = kanban.collect(_cfg(db=str(db), include_body=True, body_chars=25), NOW)
    body_val = res_with_body.records[0]["body"]
    assert len(body_val) == 25
    assert body_val.endswith("…")


def test_empty_board_and_missing_db(tmp_path):
    db = tmp_path / "empty.db"
    conn = _init_db(db)
    now_ts = int(NOW.timestamp())
    with conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, priority, created_at) VALUES (?, ?, ?, ?, ?)",
            ("t1", "Done", "done", 0, now_ts),
        )
    conn.close()

    res_empty = kanban.collect(_cfg(db=str(db)), NOW)
    assert res_empty.records == []
    assert res_empty.coverage == {"source": "kanban", "ok": True, "error": None, "n": 0}

    missing = tmp_path / "does_not_exist.db"
    res_missing = kanban.collect(_cfg(db=str(missing)), NOW)
    assert res_missing.records == []
    assert res_missing.coverage == {"source": "kanban", "ok": False, "error": "missing_db", "n": 0}
    assert not missing.exists()


def test_readonly_does_not_modify_file(tmp_path):
    db = tmp_path / "ro.db"
    conn = _init_db(db)
    now_ts = int(NOW.timestamp())
    with conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, priority, created_at) VALUES (?, ?, ?, ?, ?)",
            ("t1", "Task 1", "todo", 1, now_ts),
        )
    conn.close()

    before_bytes = db.read_bytes()
    before_stat = db.stat()
    time.sleep(0.02)
    res = kanban.collect(_cfg(db=str(db)), NOW)
    assert res.coverage["ok"] is True
    assert db.read_bytes() == before_bytes
    assert db.stat().st_mtime_ns == before_stat.st_mtime_ns


def test_board_resolution_order(tmp_path):
    root = tmp_path / "hermes"
    default_db = root / "kanban.db"
    slug_db = root / "kanban" / "boards" / "alpha" / "kanban.db"
    env_db = tmp_path / "env.db"
    explicit_db = tmp_path / "explicit.db"
    symlink_target = root / "kanban" / "boards" / "sym" / "kanban.db"
    current_link = root / "kanban" / "current"

    for p in (default_db, slug_db, env_db, explicit_db, symlink_target):
        _init_db(p).close()
    current_link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(symlink_target, current_link)

    base_env = {"HERMES_HOME": str(root)}
    # 1. Explicit cfg['db'] wins over everything
    assert kanban.resolve_db_path(
        {"db": str(explicit_db), "board": "alpha"},
        env={**base_env, "HERMES_KANBAN_DB": str(env_db), "HERMES_KANBAN_BOARD": "other"},
    ) == explicit_db
    # 2. cfg['board'] slug
    assert kanban.resolve_db_path(
        {"board": "alpha"},
        env={**base_env, "HERMES_KANBAN_DB": str(env_db)},
    ) == slug_db
    # 3. HERMES_KANBAN_DB env
    assert kanban.resolve_db_path(
        {},
        env={**base_env, "HERMES_KANBAN_DB": str(env_db), "HERMES_KANBAN_BOARD": "alpha"},
    ) == env_db
    # 4. HERMES_KANBAN_BOARD env
    assert kanban.resolve_db_path(
        {},
        env={**base_env, "HERMES_KANBAN_BOARD": "alpha"},
    ) == slug_db
    # 5. <root>/kanban/current symlink
    assert kanban.resolve_db_path({}, env=base_env) == current_link
    # 6. <root>/kanban.db default when no symlink
    current_link.unlink()
    assert kanban.resolve_db_path({}, env=base_env) == default_db


def test_config_validation():
    parsed = ccfg.parse({"schema": ccfg.SCHEMA, "kanban": {}})
    assert parsed["kanban"]["lane"] == "personal"
    assert parsed["kanban"]["stale_h"] == 72
    assert parsed["kanban"]["limit"] == 50
    assert parsed["kanban"]["include_body"] is False
    assert parsed["kanban"]["body_chars"] == 1200
    assert set(parsed["kanban"]["statuses"]) == set(kanban.DEFAULT_STATUSES)
    assert "kanban" in ccfg.DEFAULT_TIMEOUTS

    for bad in [
        {"unknown_key": 1},
        {"lane": "public"},
        {"assignees": {"a": "bogus"}},
        {"projects": {"p": "bogus"}},
        {"statuses": ["not_a_status"]},
        {"stale_h": 0},
        {"stale_h": True},
        {"limit": -1},
        {"body_chars": -5},
        {"include_body": "yes"},
        {"db": ""},
        {"board": "  "},
    ]:
        with pytest.raises(ccfg.ConfigError):
            ccfg.parse({"schema": ccfg.SCHEMA, "kanban": bad})


def test_snapshot_wires_kanban_and_failure_never_skips_tick(tmp_path):
    db = tmp_path / "kanban.db"
    conn = _init_db(db)
    now_ts = int(NOW.timestamp())
    with conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, priority, created_at) VALUES (?, ?, ?, ?, ?)",
            ("t1", "Ship feature", "todo", 2, now_ts),
        )
    conn.close()

    cfg = ccfg.parse({"schema": ccfg.SCHEMA, "kanban": {"db": str(db)}})
    snap = snapshot.build(cfg, NOW)
    assert snap["skip_tick"] is False
    assert snap["coverage"] == [{"source": "kanban", "ok": True, "error": None, "n": 1}]
    assert [r["ref"] for r in snap["records"]] == ["kanban:t1"]

    # Missing DB fails kanban coverage but never sets skip_tick.
    cfg_bad = ccfg.parse({"schema": ccfg.SCHEMA, "kanban": {"db": str(tmp_path / "missing.db")}})
    snap_bad = snapshot.build(cfg_bad, NOW)
    assert snap_bad["skip_tick"] is False
    assert snap_bad["coverage"] == [{"source": "kanban", "ok": False, "error": "missing_db", "n": 0}]
