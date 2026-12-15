"""Tests for the cloud lane guard (router.cloud_lanes + judge_tick lane filtering)."""
from __future__ import annotations

import json

import pytest

from conftest import et
from judge_helpers import (MODEL, collectors, decision, make_router, posted_user_text, ready_script, task)
from router_helpers import FakeClock, FakeTransport, completion_doc
from ruby import paths, router, store, tick

CCFG = {"schema": "ruby-collectors/v1", "timeouts_s": {"default": 2},
        **{k: {} for k in ("calendar", "travel", "todoist", "reminders", "weather", "bills", "mail")}}
T0 = et(2026, 11, 23, 9, 0)  # Monday, weekday band


class _CloudTransport(FakeTransport):
    def __call__(self, method: str, url: str, body: dict | None, connect_timeout: float, total_timeout: float,
                 headers: dict | None = None):
        return super().__call__(method, url, body, connect_timeout, total_timeout)


def _setup_data(data_dir, *, router_cfg: dict):
    (data_dir / "collectors.json").write_text(json.dumps(CCFG))
    (data_dir / "router.json").write_text(json.dumps({"schema": "ruby-router/v1", **router_cfg}))
    (data_dir / "config.json").write_text(json.dumps({"mode": "shadow", "ramp": "week1"}))
    paths.set_mode(data_dir, "shadow", by="test", now=T0)
    return data_dir


def _make_cloud_router(tmp_path, completions, **over):
    env_file = tmp_path / ".env"
    env_file.write_text("OPENROUTER_API_KEY=sk-or-test-key\n")
    cfg = {
        "cloud": True,
        "base_url": "https://openrouter.ai/api",
        "model": MODEL,
        "api_key_env": "OPENROUTER_API_KEY",
        **over,
    }
    clock = FakeClock()
    t = _CloudTransport({
        "POST /api/v1/chat/completions": [(200, completion_doc(c, model=MODEL)) for c in completions],
    }, clock=clock)
    r = router.Router({**cfg, router.ENV_FILE_KEY: str(env_file)}, transport=t,
                      clock=clock.monotonic, sleep=clock.sleep)
    return r, t, clock, cfg


def _rows(data_dir, sql, *args):
    conn = store.open_store(data_dir)
    try:
        return [dict(r) for r in conn.execute(sql, args)]
    finally:
        conn.close()


# ---------- router config & allowed_lanes ----------


def test_allowed_lanes_local_vs_cloud():
    local_cfg = router.parse_config({"model": MODEL})
    assert router.allowed_lanes(local_cfg) is None

    # Local config with cloud_lanes set: validated, still ignored when cloud is false.
    local_with_lanes = router.parse_config({"model": MODEL, "cloud_lanes": ["personal", "business"]})
    assert router.allowed_lanes(local_with_lanes) is None

    cloud_default = router.parse_config({
        "cloud": True,
        "base_url": "https://openrouter.ai/api",
        "model": MODEL,
        "api_key_env": "OPENROUTER_API_KEY",
    })
    assert router.allowed_lanes(cloud_default) == {"personal"}

    cloud_multi = router.parse_config({
        "cloud": True,
        "base_url": "https://openrouter.ai/api",
        "model": MODEL,
        "api_key_env": "OPENROUTER_API_KEY",
        "cloud_lanes": ["personal", "business"],
    })
    assert router.allowed_lanes(cloud_multi) == {"personal", "business"}

    # Missing/empty cfg stub behaves as local (no restriction).
    assert router.allowed_lanes({}) is None
    assert router.allowed_lanes(None) is None


def test_lane_guard_modes():
    local_base = {"model": MODEL}
    cloud_base = {
        "cloud": True,
        "base_url": "https://openrouter.ai/api",
        "model": MODEL,
        "api_key_env": "OPENROUTER_API_KEY",
    }

    assert router.allowed_lanes(router.parse_config({**local_base, "lane_guard": "auto"})) is None
    assert router.allowed_lanes(router.parse_config({**local_base, "lane_guard": "on"})) == {"personal"}
    assert router.allowed_lanes(router.parse_config({**local_base, "lane_guard": "off"})) is None

    assert router.allowed_lanes(router.parse_config({**cloud_base, "lane_guard": "auto"})) == {"personal"}
    assert router.allowed_lanes(router.parse_config({**cloud_base, "lane_guard": "on"})) == {"personal"}
    assert router.allowed_lanes(router.parse_config({**cloud_base, "lane_guard": "off"})) is None

    custom = router.parse_config({**local_base, "lane_guard": "on", "cloud_lanes": ["personal", "business"]})
    assert router.allowed_lanes(custom) == {"personal", "business"}


@pytest.mark.parametrize("bad", ["enabled", "yes", "", None, True, False, 123, []])
def test_lane_guard_validation_rejects_invalid(bad):
    with pytest.raises(router.ConfigError):
        router.parse_config({"model": MODEL, "lane_guard": bad})


@pytest.mark.parametrize("bad", ["personal", None, 123, {}, ["home"], ["personal", "unknown"], [1], [None]])
@pytest.mark.parametrize("cloud", [False, True])
def test_cloud_lanes_validation_rejects_invalid(bad, cloud):
    base = {"model": MODEL, "cloud_lanes": bad}
    if cloud:
        base.update({"cloud": True, "base_url": "https://openrouter.ai/api", "api_key_env": "OPENROUTER_API_KEY"})
    with pytest.raises(router.ConfigError):
        router.parse_config(base)


# ---------- tick judgment lane guard ----------


def test_cloud_router_default_lanes_drops_business_and_work(data_dir, tmp_path):
    personal = task(1, "2026-11-23", lane="personal", title="Personal dentist appointment")
    business = task(2, "2026-11-23", lane="business", title="Business invoice review")
    work = task(3, "2026-11-23", lane="work", title="Work quarterly roadmap")

    r, t, c, rcfg = _make_cloud_router(
        tmp_path,
        [decision("offer", "todoist:1", "Your personal dentist appointment is due today.")],
    )
    _setup_data(data_dir, router_cfg=rcfg)

    rec = tick.run(
        now=T0,
        collectors=collectors({"todoist": [personal, business, work]}),
        judge_router=r,
        clock=c.monotonic,
    )

    assert (rec["decision"], rec["outcome"]) == ("offer", "prepared")
    user_prompt = posted_user_text(t)
    assert "Personal dentist appointment" in user_prompt
    assert "Business invoice review" not in user_prompt
    assert "Work quarterly roadmap" not in user_prompt

    tick_row = _rows(data_dir, "SELECT records_total, records_shown, prompt_dropped, dropped_by_source FROM ticks")[0]
    assert tick_row["records_total"] == 1
    assert tick_row["records_shown"] == 1
    assert tick_row["prompt_dropped"] == 2
    assert json.loads(tick_row["dropped_by_source"]) == {"lane_guard": 2}

    snap = _rows(data_dir, "SELECT records FROM tick_snapshots")[0]
    snap_titles = [item["title"] for item in json.loads(snap["records"])]
    assert snap_titles == ["Personal dentist appointment"]


def test_missing_lane_counts_as_work_and_is_dropped(data_dir, monkeypatch):
    from ruby import judge_tick, snapshot

    personal = task(1, "2026-11-23", lane="personal", title="Personal dentist appointment")
    missing_lane = dict(task(4, "2026-11-23", lane="personal", title="Unlabelled secret item"))
    del missing_lane["lane"]

    monkeypatch.setattr(
        snapshot,
        "build",
        lambda ccfg, now, collectors=None: {
            "records": [personal, missing_lane],
            "coverage": {},
            "by_lane": {},
            "total": 2,
            "freshness": {},
            "skip_tick": False,
            "skip_reason": None,
            "hash": "snap-hash",
        },
    )
    conn = store.open_store(data_dir)
    try:
        rec = {}
        snapper = judge_tick._Snap(conn, rec, CCFG, None, {"max_silence_h": 24}, "weekday",
                                  allow_lanes={"personal", "business"})
        records, _ = snapper.collect(T0)
        assert [r["title"] for r in records] == ["Personal dentist appointment"]
        assert snapper.lane_dropped == 1
    finally:
        conn.close()


def test_cloud_router_custom_cloud_lanes_allows_business_drops_work(data_dir, tmp_path):
    personal = task(1, "2026-11-23", lane="personal", title="Personal dentist appointment")
    business = task(2, "2026-11-23", lane="business", title="Business invoice review")
    work = task(3, "2026-11-23", lane="work", title="Work quarterly roadmap")

    r, t, c, rcfg = _make_cloud_router(
        tmp_path,
        [decision("silent")],
        cloud_lanes=["personal", "business"],
    )
    _setup_data(data_dir, router_cfg=rcfg)

    rec = tick.run(
        now=T0,
        collectors=collectors({"todoist": [personal, business, work]}),
        judge_router=r,
        clock=c.monotonic,
    )

    assert rec["decision"] == "model_silent"
    user_prompt = posted_user_text(t)
    assert "Personal dentist appointment" in user_prompt
    assert "Business invoice review" in user_prompt
    assert "Work quarterly roadmap" not in user_prompt
    assert rec["prompt_dropped"] == 1
    assert rec["dropped_by_source"] == {"lane_guard": 1}


def test_local_router_passes_all_lanes_unchanged(data_dir):
    personal = task(1, "2026-11-23", lane="personal", title="Personal dentist appointment")
    business = task(2, "2026-11-23", lane="business", title="Business invoice review")
    work = task(3, "2026-11-23", lane="work", title="Work quarterly roadmap")

    _setup_data(data_dir, router_cfg={"model": MODEL})
    r, t, c = make_router(ready_script(decision("silent")))

    rec = tick.run(
        now=T0,
        collectors=collectors({"todoist": [personal, business, work]}),
        judge_router=r,
        clock=c.monotonic,
    )

    assert rec["decision"] == "model_silent"
    user_prompt = posted_user_text(t)
    assert "Personal dentist appointment" in user_prompt
    assert "Business invoice review" in user_prompt
    assert "Work quarterly roadmap" in user_prompt
    assert rec["prompt_dropped"] == 0
    assert rec["dropped_by_source"] == {}


def test_cloud_router_excludes_work_and_local_only_learned_facts(data_dir, tmp_path):
    personal = task(1, "2026-11-23", lane="personal", title="Personal dentist appointment")
    r, t, c, rcfg = _make_cloud_router(tmp_path, [decision("silent")])
    _setup_data(data_dir, router_cfg=rcfg)

    conn = store.open_store(data_dir)
    try:
        conn.execute(
            "INSERT INTO learned_facts(fact, category, source, learned_at, lane, local_only, confidence, inferred) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("Prefers morning personal errands", "routine", "user_said", "2026-11-20T10:00:00+00:00",
             "personal", 0, 0.9, 0),
        )
        conn.execute(
            "INSERT INTO learned_facts(fact, category, source, learned_at, lane, local_only, confidence, inferred) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("Work VPN token rotates on Fridays", "work", "user_said", "2026-11-20T10:00:00+00:00",
             "work", 0, 0.9, 0),
        )
        conn.execute(
            "INSERT INTO learned_facts(fact, category, source, learned_at, lane, local_only, confidence, inferred) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("Personal gate code 4321 local only", "home", "user_said", "2026-11-20T10:00:00+00:00",
             "personal", 1, 0.9, 0),
        )
        conn.commit()
    finally:
        conn.close()

    rec = tick.run(
        now=T0,
        collectors=collectors({"todoist": [personal]}),
        judge_router=r,
        clock=c.monotonic,
    )

    assert rec["decision"] == "model_silent"
    all_prompt_text = "\n".join(m["content"] for m in t.posts()[-1][2]["messages"])
    assert "Prefers morning personal errands" in all_prompt_text
    assert "Work VPN token rotates on Fridays" not in all_prompt_text
    assert "Personal gate code 4321 local only" not in all_prompt_text
    assert rec["profile_facts_total"] == 1
