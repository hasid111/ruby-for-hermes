"""Conduit SQLite collector and config/snapshot wiring tests."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from collector_helpers import NOW
from ruby import snapshot
from ruby.collectors import calendar, conduit, config as ccfg

SCHEMA_SQL = """
CREATE TABLE devices (
    id TEXT, name TEXT, last_seen TEXT, sharing TEXT
);
CREATE TABLE calendars (
    device TEXT, id TEXT, title TEXT, kind TEXT, color TEXT, source TEXT,
    writable INTEGER, shared INTEGER, is_default INTEGER, position INTEGER
);
CREATE TABLE events (
    device TEXT, id TEXT, calendar_id TEXT, title TEXT, start_utc TEXT, end_utc TEXT,
    start_local TEXT, end_local TEXT, all_day INTEGER, time_zone TEXT, location TEXT,
    lat REAL, lon REAL, url TEXT, availability TEXT, status TEXT, recurring INTEGER,
    organizer_is_me INTEGER, my_status TEXT, alarms TEXT, notes TEXT, attendees TEXT,
    received_at TEXT
);
CREATE TABLE reminders (
    device TEXT, id TEXT, list_id TEXT, title TEXT, due TEXT, due_date TEXT,
    due_utc TEXT, due_all_day INTEGER, priority INTEGER, completed INTEGER,
    completed_at TEXT, location_alarm TEXT, recurring INTEGER, url TEXT, notes TEXT,
    received_at TEXT
);
"""


def _make_db(path: Path, *, devices=(), calendars=(), events=(), reminders=(), include_devices=True) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_SQL)
    if not include_devices:
        conn.execute("DROP TABLE devices")
    elif devices:
        conn.executemany(
            "INSERT INTO devices (id, name, last_seen, sharing) VALUES (?, ?, ?, ?)",
            devices,
        )
    conn.executemany(
        "INSERT INTO calendars (device, id, title, kind) VALUES (?, ?, ?, ?)",
        calendars,
    )
    conn.executemany(
        "INSERT INTO events (device, id, calendar_id, title, start_local, end_local, all_day, location, recurring) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        events,
    )
    conn.executemany(
        "INSERT INTO reminders (device, id, list_id, title, due, due_date, due_utc, due_all_day, completed) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        reminders,
    )
    conn.commit()
    conn.close()
    return path


def test_collect_calendar_window_lanes_shape_sort_and_limit(tmp_path):
    # NOW is 2026-11-23T09:00:00-05:00
    db = _make_db(
        tmp_path / "conduit.sqlite3",
        calendars=[
            ("dev1", "cal-work", "Work", "event"),
            ("dev1", "cal-pers", "Personal", "event"),
            ("dev1", "cal-ign", "Holidays", "event"),
            ("dev1", "cal-unm", "Other", "event"),
        ],
        events=[
            # Past (before NOW) -> excluded
            ("dev1", "e-past", "cal-work", "Past", "2026-11-23T08:00:00-05:00", "2026-11-23T08:30:00-05:00", 0, None, 0),
            # Beyond 24h horizon -> excluded
            ("dev1", "e-far", "cal-work", "Far", "2026-11-24T10:00:00-05:00", "2026-11-24T11:00:00-05:00", 0, None, 0),
            # Ignored calendar -> dropped
            ("dev1", "e-ign", "cal-ign", "Holiday", "2026-11-23T12:00:00-05:00", "2026-11-23T13:00:00-05:00", 1, None, 0),
            # Personal (later)
            ("dev1", "e-pers", "cal-pers", "Dentist", "2026-11-23T15:00:00-05:00", "2026-11-23T16:00:00-05:00", 0,
             "https://zoom.us/j/123", 1),
            # Work (earlier)
            ("dev1", "e-work", "cal-work", "Standup", "2026-11-23T10:00:00-05:00", "2026-11-23T10:30:00-05:00", 0,
             "Room 4", 0),
            # Unmapped (middle) -> falls to unmapped_lane
            ("dev1", "e-unm", "cal-unm", "Unmapped", "2026-11-23T12:00:00-05:00", "2026-11-23T12:30:00-05:00", 0,
             None, 0),
        ],
    )
    cfg = {
        "db": str(db),
        "calendars": {"Work": "work", "Personal": "personal", "Holidays": "ignore"},
        "unmapped_lane": "business",
        "horizon_h": 24,
        "limit": 300,
    }
    res = conduit.collect_calendar(cfg, NOW)
    assert res.coverage == {"source": "calendar", "ok": True, "error": None, "n": 3}
    assert [r["event_id"] for r in res.records] == ["e-work", "e-unm", "e-pers"]
    assert [r["lane"] for r in res.records] == ["work", "business", "personal"]

    # Record shape/field set identical to calendar._record
    work_rec, _, pers_rec = res.records
    expected_work = calendar._record(
        {"id": "e-work", "occurrence": "2026-11-23T10:00:00-05:00", "title": "Standup",
         "start": "2026-11-23T10:00:00-05:00", "end": "2026-11-23T10:30:00-05:00",
         "allDay": False, "location": "Room 4"},
        "work",
        work_rec["fetched_at"],
    )
    assert work_rec == expected_work
    assert set(work_rec) == set(expected_work)

    expected_pers = calendar._record(
        {"id": "e-pers", "occurrence": "2026-11-23T15:00:00-05:00", "title": "Dentist",
         "start": "2026-11-23T15:00:00-05:00", "end": "2026-11-23T16:00:00-05:00",
         "allDay": False, "location": "https://zoom.us/j/123", "calendar": "Personal", "recurring": True},
        "personal",
        pers_rec["fetched_at"],
    )
    assert pers_rec == expected_pers
    assert pers_rec["ref"] == calendar.event_ref("e-pers", "2026-11-23T15:00:00-05:00")
    assert pers_rec["virtual"] is True

    # Respect limit
    res_lim = conduit.collect_calendar({**cfg, "limit": 2}, NOW)
    assert [r["event_id"] for r in res_lim.records] == ["e-work", "e-unm"]
    assert res_lim.coverage["n"] == 2


def test_collect_reminders_empty_and_populated(tmp_path):
    empty_db = _make_db(tmp_path / "empty.sqlite3")
    res_empty = conduit.collect_reminders({"db": str(empty_db)}, NOW)
    assert res_empty.records == []
    assert res_empty.coverage == {"source": "reminders", "ok": True, "error": None, "n": 0}

    db = _make_db(
        tmp_path / "rem.sqlite3",
        calendars=[("dev1", "list-home", "Home", "reminder"), ("dev1", "list-ign", "Groceries", "reminder")],
        reminders=[
            # Completed -> skipped
            ("dev1", "r-done", "list-home", "Done", "2026-11-23T10:00:00-05:00", None, None, 0, 1),
            # Ignored list -> dropped
            ("dev1", "r-ign", "list-ign", "Milk", "2026-11-23T11:00:00-05:00", None, None, 0, 0),
            # Overdue in Home -> personal
            ("dev1", "r-over", "list-home", "Pay tax", "2026-11-23T08:00:00-05:00", None, None, 0, 0),
            # Unmapped list_id (not in calendars) -> fallback to unmapped_lane ("work")
            ("dev1", "r-unm", "list-raw-id", "Call boss", "2026-11-23T14:00:00-05:00", None, None, 0, 0),
            # Beyond horizon -> excluded
            ("dev1", "r-far", "list-home", "Later", "2026-11-28T14:00:00-05:00", None, None, 0, 0),
        ],
    )
    cfg = {
        "db": str(db),
        "reminders_lists": {"Home": "personal", "Groceries": "ignore"},
        "unmapped_lane": "work",
        "horizon_h": 24,
    }
    res = conduit.collect_reminders(cfg, NOW)
    assert res.coverage == {"source": "reminders", "ok": True, "error": None, "n": 2}
    assert [r["ref"] for r in res.records] == ["reminder:r-over", "reminder:r-unm"]
    r0, r1 = res.records
    assert r0["lane"] == "personal" and r0["overdue"] is True and r0["list"] == "Home"
    assert r0["source"] == "reminders" and r0["title"] == "Pay tax"
    assert r1["lane"] == "work" and r1["overdue"] is False and "list" not in r1


def test_missing_db_returns_failed_coverage_without_exception(tmp_path):
    missing = tmp_path / "does-not-exist.sqlite3"
    for fn in (conduit.collect_calendar, conduit.collect_reminders):
        res = fn({"db": str(missing)}, NOW)
        assert res.records == []
        assert res.coverage["ok"] is False
        assert isinstance(res.coverage["error"], str) and 0 < len(res.coverage["error"]) <= 40
    assert not missing.exists()


def test_store_opened_read_only_bytes_and_mtime_unchanged(tmp_path):
    db = _make_db(
        tmp_path / "ro.sqlite3",
        calendars=[("dev1", "c1", "Work", "event")],
        events=[("dev1", "e1", "c1", "Meeting", "2026-11-23T10:00:00-05:00", "2026-11-23T11:00:00-05:00", 0, None, 0)],
    )
    before_bytes = db.read_bytes()
    before_mtime = db.stat().st_mtime_ns

    res_cal = conduit.collect_calendar({"db": str(db)}, NOW)
    res_rem = conduit.collect_reminders({"db": str(db)}, NOW)

    assert res_cal.coverage["ok"] is True
    assert res_rem.coverage["ok"] is True
    assert db.read_bytes() == before_bytes
    assert db.stat().st_mtime_ns == before_mtime


def test_snapshot_default_collectors_switches_backend(tmp_path, monkeypatch):
    db = _make_db(
        tmp_path / "snap.sqlite3",
        calendars=[("dev1", "c1", "Work", "event")],
        events=[("dev1", "e1", "c1", "Sync", "2026-11-23T10:00:00-05:00", "2026-11-23T11:00:00-05:00", 0, None, 0)],
        reminders=[("dev1", "r1", "c1", "Ping", "2026-11-23T11:00:00-05:00", None, None, 0, 0)],
    )
    conduit_cfg = ccfg.parse({
        "schema": "ruby-collectors/v1",
        "backend": "conduit",
        "conduit": {"db": str(db), "calendars": {"Work": "work"}, "reminders_lists": {"Work": "personal"}},
        "calendar": {},
        "reminders": {},
    })
    fns = snapshot.default_collectors(conduit_cfg)
    cal_res = fns["calendar"](conduit_cfg["calendar"], NOW)
    rem_res = fns["reminders"](conduit_cfg["reminders"], NOW)
    assert cal_res.coverage["ok"] is True and len(cal_res.records) == 1
    assert rem_res.coverage["ok"] is True and len(rem_res.records) == 1

    # Default (no backend) still uses almanac
    almanac_cfg = ccfg.parse({"schema": "ruby-collectors/v1", "calendar": {}, "reminders": {}})
    assert almanac_cfg["backend"] == "almanac"
    fns_alm = snapshot.default_collectors(almanac_cfg)
    monkeypatch.setattr("ruby.collectors.almanac.sys.platform", "linux")
    assert fns_alm["calendar"](almanac_cfg["calendar"], NOW).coverage["error"] == "unsupported_platform"
    assert fns_alm["reminders"](almanac_cfg["reminders"], NOW).coverage["error"] == "unsupported_platform"


def test_config_conduit_validation():
    with pytest.raises(ccfg.ConfigError):
        ccfg.parse({"schema": "ruby-collectors/v1", "backend": "icloud"})
    with pytest.raises(ccfg.ConfigError):
        ccfg.parse({"schema": "ruby-collectors/v1", "backend": "conduit", "conduit": {"unknown_key": 1}})
    with pytest.raises(ccfg.ConfigError):
        ccfg.parse({"schema": "ruby-collectors/v1", "backend": "conduit", "conduit": {"unmapped_lane": "bogus"}})
    with pytest.raises(ccfg.ConfigError):
        ccfg.parse({"schema": "ruby-collectors/v1", "backend": "conduit",
                    "conduit": {"calendars": {"Home": "bogus"}}})
    for bad_dev in ("", "   ", 123, True):
        with pytest.raises(ccfg.ConfigError):
            ccfg.parse({"schema": "ruby-collectors/v1", "backend": "conduit",
                        "conduit": {"device": bad_dev}})

    parsed = ccfg.parse({"schema": "ruby-collectors/v1", "backend": "conduit", "conduit": {}})
    assert parsed["conduit"] == {
        "db": None, "device": None, "calendars": {}, "reminders_lists": {},
        "unmapped_lane": "work", "horizon_h": 24, "limit": 300,
    }
    parsed_dev = ccfg.parse({"schema": "ruby-collectors/v1", "backend": "conduit",
                             "conduit": {"device": "dev-1"}})
    assert parsed_dev["conduit"]["device"] == "dev-1"


def test_collect_calendar_picks_freshest_device_and_dedupes(tmp_path):
    # Regression for 10 rows / 3 unique refs across two devices: freshest device wins and refs are deduped.
    db = _make_db(
        tmp_path / "multi.sqlite3",
        devices=[
            ("stale-dev", "Old iPhone", "2026-11-04T02:33:25+00:00", '{"calendar":"full","details":false}'),
            ("fresh-dev", "New iPhone", "2026-11-23T13:55:00+00:00", '{"calendar":"full","details":true}'),
        ],
        calendars=[
            ("stale-dev", "c-work", "Work", "event"),
            ("fresh-dev", "c-work", "Work", "event"),
        ],
        events=[
            # Fresh device: 5 rows covering 3 unique (id, occurrence) refs
            ("fresh-dev", "e1", "c-work", "Fresh Standup", "2026-11-23T10:00:00-05:00",
             "2026-11-23T10:30:00-05:00", 0, "Room A", 1),
            ("fresh-dev", "e1", "c-work", "Fresh Standup", "2026-11-23T10:00:00-05:00",
             "2026-11-23T10:30:00-05:00", 0, "Room A", 1),
            ("fresh-dev", "e2", "c-work", "Fresh 1:1", "2026-11-23T11:00:00-05:00",
             "2026-11-23T11:30:00-05:00", 0, "Zoom", 0),
            ("fresh-dev", "e3", "c-work", "Fresh Review", "2026-11-23T14:00:00-05:00",
             "2026-11-23T15:00:00-05:00", 0, "Room B", 0),
            ("fresh-dev", "e3", "c-work", "Fresh Review", "2026-11-23T14:00:00-05:00",
             "2026-11-23T15:00:00-05:00", 0, "Room B", 0),
            # Stale device: 5 rows (same 3 refs + extra stale-only event) -> must be completely ignored
            ("stale-dev", "e1", "c-work", "Stale Standup", "2026-11-23T10:00:00-05:00",
             "2026-11-23T10:30:00-05:00", 0, None, 1),
            ("stale-dev", "e2", "c-work", "Stale 1:1", "2026-11-23T11:00:00-05:00",
             "2026-11-23T11:30:00-05:00", 0, None, 0),
            ("stale-dev", "e3", "c-work", "Stale Review", "2026-11-23T14:00:00-05:00",
             "2026-11-23T15:00:00-05:00", 0, None, 0),
            ("stale-dev", "e-stale-only", "c-work", "Deleted Meeting", "2026-11-23T16:00:00-05:00",
             "2026-11-23T16:30:00-05:00", 0, None, 0),
            ("stale-dev", "e1", "c-work", "Stale Standup", "2026-11-23T10:00:00-05:00",
             "2026-11-23T10:30:00-05:00", 0, None, 1),
        ],
    )
    res = conduit.collect_calendar({"db": str(db), "calendars": {"Work": "work"}}, NOW)
    assert res.coverage == {"source": "calendar", "ok": True, "error": None, "n": len(res.records)}
    assert len(res.records) == 3
    assert len({r["ref"] for r in res.records}) == 3
    assert [r["title"] for r in res.records] == ["Fresh Standup", "Fresh 1:1", "Fresh Review"]
    assert all("Stale" not in r["title"] and r["event_id"] != "e-stale-only" for r in res.records)


def test_collect_calendar_device_override_picks_explicit_device(tmp_path):
    db = _make_db(
        tmp_path / "override.sqlite3",
        devices=[
            ("stale-dev", "Old", 1000, "{}"),
            ("fresh-dev", "New", 2000, "{}"),
        ],
        calendars=[("stale-dev", "c1", "Work", "event"), ("fresh-dev", "c1", "Work", "event")],
        events=[
            ("stale-dev", "e1", "c1", "From Stale", "2026-11-23T10:00:00-05:00",
             "2026-11-23T10:30:00-05:00", 0, None, 0),
            ("fresh-dev", "e1", "c1", "From Fresh", "2026-11-23T10:00:00-05:00",
             "2026-11-23T10:30:00-05:00", 0, None, 0),
        ],
    )
    res = conduit.collect_calendar({"db": str(db), "device": "stale-dev"}, NOW)
    assert res.coverage == {"source": "calendar", "ok": True, "error": None, "n": len(res.records)}
    assert [r["title"] for r in res.records] == ["From Stale"]


def test_collect_calendar_devices_missing_or_uncomparable_falls_back_and_dedupes(tmp_path):
    events = [
        ("dev1", "e1", "c1", "Standup", "2026-11-23T10:00:00-05:00", "2026-11-23T10:30:00-05:00", 0, None, 0),
        ("dev2", "e1", "c1", "Standup", "2026-11-23T10:00:00-05:00", "2026-11-23T10:30:00-05:00", 0, None, 0),
    ]
    cals = [("dev1", "c1", "Work", "event"), ("dev2", "c1", "Work", "event")]

    # Empty devices table -> fallback + dedupe
    db_empty = _make_db(tmp_path / "empty_dev.sqlite3", devices=[], calendars=cals, events=events)
    res_empty = conduit.collect_calendar({"db": str(db_empty)}, NOW)
    assert res_empty.coverage == {"source": "calendar", "ok": True, "error": None, "n": len(res_empty.records)}
    assert len(res_empty.records) == 1

    # Missing devices table -> fallback + dedupe
    db_missing = _make_db(tmp_path / "no_dev.sqlite3", include_devices=False, calendars=cals, events=events)
    res_missing = conduit.collect_calendar({"db": str(db_missing)}, NOW)
    assert res_missing.coverage == {"source": "calendar", "ok": True, "error": None, "n": len(res_missing.records)}
    assert len(res_missing.records) == 1

    # Non-numeric/absent last_seen sorts last; valid numeric wins
    db_mixed = _make_db(
        tmp_path / "mixed_dev.sqlite3",
        devices=[("dev1", "One", "not-a-timestamp", "{}"), ("dev2", "Two", "1700000000", "{}")],
        calendars=cals,
        events=[
            ("dev1", "e1", "c1", "From Dev1", "2026-11-23T10:00:00-05:00", "2026-11-23T10:30:00-05:00", 0, None, 0),
            ("dev2", "e1", "c1", "From Dev2", "2026-11-23T10:00:00-05:00", "2026-11-23T10:30:00-05:00", 0, None, 0),
        ],
    )
    res_mixed = conduit.collect_calendar({"db": str(db_mixed)}, NOW)
    assert res_mixed.coverage["n"] == len(res_mixed.records) == 1
    assert res_mixed.records[0]["title"] == "From Dev2"


def test_collect_reminders_picks_freshest_device_and_dedupes(tmp_path):
    db = _make_db(
        tmp_path / "rem_multi.sqlite3",
        devices=[
            ("stale-dev", "Old", "2026-11-01T00:00:00+00:00", "{}"),
            ("fresh-dev", "New", "2026-11-23T13:00:00+00:00", "{}"),
        ],
        calendars=[("stale-dev", "l1", "Home", "reminder"), ("fresh-dev", "l1", "Home", "reminder")],
        reminders=[
            ("fresh-dev", "r1", "l1", "Fresh Task", "2026-11-23T10:00:00-05:00", None, None, 0, 0),
            ("fresh-dev", "r1", "l1", "Fresh Task", "2026-11-23T10:00:00-05:00", None, None, 0, 0),
            ("stale-dev", "r1", "l1", "Stale Task", "2026-11-23T10:00:00-05:00", None, None, 0, 0),
            ("stale-dev", "r-old", "l1", "Stale Only", "2026-11-23T11:00:00-05:00", None, None, 0, 0),
        ],
    )
    res = conduit.collect_reminders({"db": str(db), "reminders_lists": {"Home": "personal"}}, NOW)
    assert res.coverage == {"source": "reminders", "ok": True, "error": None, "n": len(res.records)}
    assert [r["title"] for r in res.records] == ["Fresh Task"]

    # Explicit device override
    res_ovr = conduit.collect_reminders({"db": str(db), "device": "stale-dev"}, NOW)
    assert res_ovr.coverage == {"source": "reminders", "ok": True, "error": None, "n": len(res_ovr.records)}
    assert [r["title"] for r in res_ovr.records] == ["Stale Task", "Stale Only"]
