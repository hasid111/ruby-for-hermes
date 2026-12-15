"""Tests for local OpenAI-compatible endpoint support (openai_api + base_url path + lane_guard)."""
from __future__ import annotations

import json

import pytest

from conftest import et
from judge_helpers import collectors, decision, posted_user_text, task
from router_helpers import FakeClock, FakeTransport, completion_doc, models_doc, slots_doc
from ruby import paths, router, tick

MODEL = "ruby"
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["ok"],
    "properties": {"ok": {"type": "boolean"}},
}
MSGS = [{"role": "user", "content": "ping"}]
CCFG = {"schema": "ruby-collectors/v1", "timeouts_s": {"default": 2},
        **{k: {} for k in ("calendar", "travel", "todoist", "reminders", "weather", "bills", "mail")}}
T0 = et(2026, 11, 23, 9, 0)


# ---------- config validation ----------


@pytest.mark.parametrize("bad", ["yes", 1, 0, None, []])
def test_openai_api_must_be_bool(bad):
    with pytest.raises(router.ConfigError):
        router.parse_config({"model": MODEL, "openai_api": bad})


def test_loopback_base_url_with_path_parses_and_fallback_still_rejects_path():
    cfg = router.parse_config({
        "base_url": "http://127.0.0.1:8642/p/ruby/",
        "model": MODEL,
        "models_path": "/v1/models",
        "openai_api": True,
        "lane_guard": "on",
    })
    assert cfg["base_url"] == "http://127.0.0.1:8642/p/ruby"
    assert cfg["models_path"] == "/v1/models"
    assert cfg["openai_api"] is True
    assert cfg["lane_guard"] == "on"

    with pytest.raises(router.ConfigError, match="scheme://host:port only"):
        router.parse_config({
            "model": MODEL,
            "fallbacks": [{"label": "fb", "base_url": "http://127.0.0.1:8642/p/ruby", "model": "fb"}],
        })


# ---------- request body behaviour ----------


def test_openai_api_false_default_is_llamacpp_identical():
    clock = FakeClock()
    t = FakeTransport({
        "GET /models": [(200, models_doc([(MODEL, "loaded")]))],
        "GET /slots": [(200, slots_doc([False]))],
        "POST /v1/chat/completions": [(200, completion_doc({"ok": True}, model=MODEL))],
    }, clock=clock)
    r = router.Router(
        {"model": MODEL, "cloud_response_format": "prompt"},
        transport=t, clock=clock.monotonic, sleep=clock.sleep,
    )
    res = r.complete(MSGS, SCHEMA, "ok_schema", deadline_s=5)
    assert res.outcome == "ok"
    body = t.posts()[0][2]
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    # cloud: false + openai_api: false still ignores cloud_response_format
    assert body["response_format"]["type"] == "json_schema"


@pytest.mark.parametrize("fmt,expect_rf", [("json_schema", True), ("prompt", False)])
def test_openai_api_true_local_omits_chat_template_kwargs_and_honours_response_format(fmt, expect_rf):
    clock = FakeClock()
    t = FakeTransport({
        "GET /p/ruby/v1/models": [(200, {"data": [{"id": MODEL}]})],
        "POST /p/ruby/v1/chat/completions": [(200, completion_doc({"ok": True}, model=MODEL))],
    }, clock=clock)
    r = router.Router({
        "base_url": "http://127.0.0.1:8642/p/ruby",
        "model": MODEL,
        "models_path": "/v1/models",
        "openai_api": True,
        "cloud_response_format": fmt,
    }, transport=t, clock=clock.monotonic, sleep=clock.sleep)

    res = r.complete(MSGS, SCHEMA, "ok_schema", deadline_s=5)
    assert res.outcome == "ok"

    urls = [call[1] for call in t.calls]
    assert "http://127.0.0.1:8642/p/ruby/v1/models" in urls
    assert "http://127.0.0.1:8642/p/ruby/v1/chat/completions" in urls

    body = t.posts()[0][2]
    assert "chat_template_kwargs" not in body
    if expect_rf:
        assert body["response_format"] == {
            "type": "json_schema",
            "json_schema": {"name": "ok_schema", "strict": True, "schema": SCHEMA},
        }
    else:
        assert "response_format" not in body


def test_openai_api_true_with_cloud_true(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("OPENROUTER_API_KEY=sk-or-test\n")
    clock = FakeClock()

    class _HeaderTransport(FakeTransport):
        def __call__(self, method, url, body, connect_timeout, total_timeout, headers=None):
            return super().__call__(method, url, body, connect_timeout, total_timeout)

    t = _HeaderTransport({
        "POST /api/v1/chat/completions": [(200, completion_doc({"ok": True}, model=MODEL))],
    }, clock=clock)
    r = router.Router({
        "cloud": True,
        "openai_api": True,
        "base_url": "https://openrouter.ai/api",
        "model": MODEL,
        "api_key_env": "OPENROUTER_API_KEY",
        "cloud_response_format": "prompt",
        router.ENV_FILE_KEY: str(env_file),
    }, transport=t, clock=clock.monotonic, sleep=clock.sleep)

    res = r.complete(MSGS, SCHEMA, "ok_schema", deadline_s=5)
    assert res.outcome == "ok"
    body = t.posts()[0][2]
    assert "chat_template_kwargs" not in body
    assert "response_format" not in body


# ---------- end-to-end loopback + lane_guard: "on" ----------


def test_loopback_openai_api_with_lane_guard_on_end_to_end(data_dir):
    personal = task(1, "2026-11-23", lane="personal", title="Personal dentist appointment")
    business = task(2, "2026-11-23", lane="business", title="Business invoice review")
    work = task(3, "2026-11-23", lane="work", title="Work quarterly roadmap")

    rcfg = {
        "base_url": "http://127.0.0.1:8642/p/ruby",
        "model": MODEL,
        "models_path": "/v1/models",
        "openai_api": True,
        "lane_guard": "on",
    }
    (data_dir / "collectors.json").write_text(json.dumps(CCFG))
    (data_dir / "router.json").write_text(json.dumps({"schema": "ruby-router/v1", **rcfg}))
    (data_dir / "config.json").write_text(json.dumps({"mode": "shadow", "ramp": "week1"}))
    paths.set_mode(data_dir, "shadow", by="test", now=T0)

    clock = FakeClock()
    t = FakeTransport({
        "GET /p/ruby/v1/models": [(200, {"data": [{"id": MODEL}]})],
        "POST /p/ruby/v1/chat/completions": [
            (200, completion_doc(decision("offer", "todoist:1", "Dentist today."), model=MODEL)),
        ],
    }, clock=clock)
    r = router.Router(rcfg, transport=t, clock=clock.monotonic, sleep=clock.sleep)

    rec = tick.run(
        now=T0,
        collectors=collectors({"todoist": [personal, business, work]}),
        judge_router=r,
        clock=clock.monotonic,
    )

    assert (rec["decision"], rec["outcome"]) == ("offer", "prepared")
    assert rec["prompt_dropped"] == 2
    assert rec["dropped_by_source"] == {"lane_guard": 2}

    user_prompt = posted_user_text(t)
    assert "Personal dentist appointment" in user_prompt
    assert "Business invoice review" not in user_prompt
    assert "Work quarterly roadmap" not in user_prompt

    _, post_url, post_body, _, _ = t.posts()[0]
    assert post_url == "http://127.0.0.1:8642/p/ruby/v1/chat/completions"
    assert "chat_template_kwargs" not in post_body
