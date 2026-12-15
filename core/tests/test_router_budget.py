"""Tests for monthly USD spend cap in ruby.router and its callers."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from router_helpers import FakeClock, FakeTransport, completion_doc, models_doc, slots_doc
from ruby import bench, judge, prompt, router
import rubyctl

MODEL = "deepseek/deepseek-v4.1-flash-1214"
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items"],
    "properties": {"items": {"type": "array"}},
}
MSGS = [{"role": "user", "content": "invented"}]


class CloudTransport(FakeTransport):
    def __init__(self, script: dict, clock: FakeClock | None = None):
        super().__init__(script, clock)
        self.headers_seen: list[dict | None] = []

    def __call__(self, method: str, url: str, body: dict | None, connect_timeout: float, total_timeout: float,
                 headers: dict | None = None):
        self.headers_seen.append(headers)
        return super().__call__(method, url, body, connect_timeout, total_timeout)


def _cloud_cfg(tmp_path, **over):
    env_file = tmp_path / ".env"
    if not env_file.exists():
        env_file.write_text("OPENROUTER_API_KEY=sk-or-test-key\n")
    cfg = {
        "cloud": True,
        "base_url": "https://api.openai.com",
        "model": MODEL,
        "api_key_env": "OPENROUTER_API_KEY",
        router.ENV_FILE_KEY: str(env_file),
    }
    cfg.update(over)
    return cfg


def _ok_transport(prompt_tokens: int = 3511, completion_tokens: int = 166):
    return CloudTransport({
        "POST /v1/chat/completions": [(200, completion_doc({"items": []}, model=MODEL,
                                                           prompt_tokens=prompt_tokens,
                                                           completion_tokens=completion_tokens))]
    }, FakeClock())


# ---------- config validation ----------

@pytest.mark.parametrize("bad", [0, -1.0, True, "2.0", float("inf"), float("nan")])
def test_budget_usd_month_rejects_invalid(bad):
    with pytest.raises(router.ConfigError):
        router.parse_config({"base_url": "http://127.0.0.1:18080", "model": "m", "budget_usd_month": bad})


@pytest.mark.parametrize("key", ["price_in_per_mtok", "price_out_per_mtok"])
@pytest.mark.parametrize("bad", [-0.01, True, "0.10", float("inf")])
def test_prices_reject_invalid(key, bad):
    with pytest.raises(router.ConfigError):
        router.parse_config({"base_url": "http://127.0.0.1:18080", "model": "m", key: bad})


@pytest.mark.parametrize("bad", ["", "   ", 123, True])
def test_budget_state_file_rejects_invalid(bad):
    with pytest.raises(router.ConfigError):
        router.parse_config({"base_url": "http://127.0.0.1:18080", "model": "m", "budget_state_file": bad})


def test_load_config_sets_default_budget_state_file(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "router.json").write_text(json.dumps({
        "schema": router.SCHEMA,
        "base_url": "http://127.0.0.1:18080",
        "model": "m",
        "budget_usd_month": 2.0,
    }))
    cfg = router.load_config(data_dir)
    assert cfg[router.BUDGET_STATE_FILE_KEY] == str(data_dir / "router_spend.json")


# ---------- regression & enforcement ----------

def test_no_budget_configured_writes_no_ledger(tmp_path):
    ledger = tmp_path / "spend.json"
    tr = FakeTransport({
        "GET /models": [(200, models_doc([("m", "loaded")]))],
        "GET /slots": [(200, slots_doc([False]))],
        "POST /v1/chat/completions": [(200, completion_doc({"items": []}, model="m",
                                                           prompt_tokens=1000, completion_tokens=500))],
    }, FakeClock())
    r = router.Router({"base_url": "http://127.0.0.1:18080", "model": "m", "budget_state_file": str(ledger)},
                      transport=tr, clock=tr.clock.monotonic, sleep=tr.clock.sleep)
    res = r.complete(MSGS, SCHEMA, deadline_s=5)
    assert res.outcome == "ok"
    assert not ledger.exists()


def test_none_budget_with_prices_still_no_enforcement(tmp_path):
    ledger = tmp_path / "spend.json"
    tr = _ok_transport(10_000_000, 10_000_000)
    r = router.Router(_cloud_cfg(
        tmp_path,
        budget_usd_month=None,
        price_in_per_mtok=0.10,
        price_out_per_mtok=0.40,
        budget_state_file=str(ledger),
    ), transport=tr, clock=tr.clock.monotonic, sleep=tr.clock.sleep)
    res = r.complete(MSGS, SCHEMA, deadline_s=5)
    assert res.outcome == "ok"
    assert len(tr.posts()) == 1
    assert not ledger.exists()


def test_under_cap_records_exact_cost(tmp_path):
    ledger = tmp_path / "spend.json"
    tr = _ok_transport(prompt_tokens=3511, completion_tokens=166)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    r = router.Router(_cloud_cfg(
        tmp_path,
        budget_usd_month=2.00,
        price_in_per_mtok=0.10,
        price_out_per_mtok=0.40,
        budget_state_file=str(ledger),
    ), transport=tr, clock=tr.clock.monotonic, sleep=tr.clock.sleep, utc_now=lambda: now)

    res = r.complete(MSGS, SCHEMA, deadline_s=5)
    assert res.outcome == "ok"
    expected_usd = (3511 / 1e6) * 0.10 + (166 / 1e6) * 0.40
    doc = json.loads(ledger.read_text())
    assert doc["2026-12"]["usd"] == pytest.approx(expected_usd, rel=0, abs=1e-12)
    assert doc["2026-12"]["in"] == 3511
    assert doc["2026-12"]["out"] == 166
    assert doc["2026-12"]["calls"] == 1


@pytest.mark.parametrize("spent", [2.00, 2.50])
def test_at_or_over_cap_blocks_before_transport(tmp_path, spent):
    ledger = tmp_path / "spend.json"
    ledger.write_text(json.dumps({"2026-12": {"usd": spent, "in": 100, "out": 50, "calls": 4}}))
    tr = _ok_transport()
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    r = router.Router(_cloud_cfg(
        tmp_path,
        budget_usd_month=2.00,
        price_in_per_mtok=0.10,
        price_out_per_mtok=0.40,
        budget_state_file=str(ledger),
    ), transport=tr, clock=tr.clock.monotonic, sleep=tr.clock.sleep, utc_now=lambda: now)

    res = r.complete(MSGS, SCHEMA, deadline_s=5)
    assert res.outcome == "budget_exceeded"
    assert res.error == "month_cap"
    assert tr.calls == []
    assert json.loads(ledger.read_text())["2026-12"]["calls"] == 4


def test_month_rollover_resets_spend(tmp_path):
    ledger = tmp_path / "spend.json"
    ledger.write_text(json.dumps({"2026-11": {"usd": 5.00, "in": 1000, "out": 500, "calls": 10}}))
    tr = _ok_transport(prompt_tokens=1000, completion_tokens=500)
    now = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    r = router.Router(_cloud_cfg(
        tmp_path,
        budget_usd_month=2.00,
        price_in_per_mtok=0.10,
        price_out_per_mtok=0.40,
        budget_state_file=str(ledger),
    ), transport=tr, clock=tr.clock.monotonic, sleep=tr.clock.sleep, utc_now=lambda: now)

    res = r.complete(MSGS, SCHEMA, deadline_s=5)
    assert res.outcome == "ok"
    assert len(tr.posts()) == 1
    doc = json.loads(ledger.read_text())
    assert doc["2026-11"]["usd"] == 5.00
    assert doc["2026-12"]["calls"] == 1


def test_corrupt_ledger_fails_closed_before_transport(tmp_path):
    ledger = tmp_path / "spend.json"
    ledger.write_text("{not valid json")
    tr = _ok_transport()
    r = router.Router(_cloud_cfg(
        tmp_path,
        budget_usd_month=2.00,
        price_in_per_mtok=0.10,
        price_out_per_mtok=0.40,
        budget_state_file=str(ledger),
    ), transport=tr, clock=tr.clock.monotonic, sleep=tr.clock.sleep)

    res = r.complete(MSGS, SCHEMA, deadline_s=5)
    assert res.outcome == "budget_exceeded"
    assert res.error == "budget_state_error"
    assert tr.calls == []


def test_failed_call_adds_no_cost(tmp_path):
    ledger = tmp_path / "spend.json"
    tr = CloudTransport({"POST /v1/chat/completions": [(500, {"error": "boom"})]}, FakeClock())
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    r = router.Router(_cloud_cfg(
        tmp_path,
        budget_usd_month=2.00,
        price_in_per_mtok=0.10,
        price_out_per_mtok=0.40,
        budget_state_file=str(ledger),
    ), transport=tr, clock=tr.clock.monotonic, sleep=tr.clock.sleep, utc_now=lambda: now)

    res = r.complete(MSGS, SCHEMA, deadline_s=5)
    assert res.outcome == "http_error"
    assert not ledger.exists()


# ---------- caller & status integration ----------

def test_judge_and_bench_treat_budget_exceeded_as_unavailable(tmp_path):
    ledger = tmp_path / "spend.json"
    ledger.write_text(json.dumps({"2026-12": {"usd": 2.00, "in": 100, "out": 50, "calls": 3}}))
    tr = _ok_transport()
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    r = router.Router(_cloud_cfg(
        tmp_path,
        budget_usd_month=2.00,
        price_in_per_mtok=0.10,
        price_out_per_mtok=0.40,
        budget_state_file=str(ledger),
    ), transport=tr, clock=tr.clock.monotonic, sleep=tr.clock.sleep, utc_now=lambda: now)

    p = prompt.build([], now, band="midday", facts=[])
    j = judge.judge(r, p, 5.0)
    assert j.outcome == "budget_exceeded"
    assert j.decision is None
    assert "budget_exceeded" in bench.UNAVAILABLE
    assert tr.calls == []


def test_rubyctl_budget_report(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    (data_dir / "router.json").write_text(json.dumps({
        "schema": router.SCHEMA,
        "base_url": "http://127.0.0.1:18080",
        "model": "m",
    }))
    assert rubyctl.router_budget_report(data_dir, now=now) is None

    (data_dir / "router.json").write_text(json.dumps({
        "schema": router.SCHEMA,
        "base_url": "http://127.0.0.1:18080",
        "model": "m",
        "budget_usd_month": 2.0,
    }))
    assert rubyctl.router_budget_report(data_dir, now=now) == "budget: $0.0000 / $2.00 this month (UTC); 0 calls"

    (data_dir / "router_spend.json").write_text(json.dumps({
        "2026-12": {"usd": 0.0012, "in": 3511, "out": 166, "calls": 3}
    }))
    assert rubyctl.router_budget_report(data_dir, now=now) == "budget: $0.0012 / $2.00 this month (UTC); 3 calls"

    (data_dir / "router_spend.json").write_text("{corrupt")
    assert rubyctl.router_budget_report(data_dir, now=now) == "budget: unreadable (budget_state_error) / $2.00 this month (UTC)"
