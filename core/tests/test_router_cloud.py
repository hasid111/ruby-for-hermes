"""Tests for opt-in cloud endpoint mode in ruby.router."""
from __future__ import annotations

import pytest

from router_helpers import FakeClock, FakeTransport, completion_doc
from ruby import router

MODEL = "anthropic/claude-sonnet-4"
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items"],
    "properties": {"items": {"type": "array"}},
}
MSGS = [{"role": "user", "content": "invented"}]


class CloudTransport(FakeTransport):
    """FakeTransport that also accepts and records ``headers`` for authenticated cloud calls."""

    def __init__(self, script: dict, clock: FakeClock | None = None):
        super().__init__(script, clock)
        self.headers_seen: list[dict | None] = []

    def __call__(self, method: str, url: str, body: dict | None, connect_timeout: float, total_timeout: float,
                 headers: dict | None = None):
        self.headers_seen.append(headers)
        return super().__call__(method, url, body, connect_timeout, total_timeout)


def cloud_cfg(**over):
    base = {
        "cloud": True,
        "base_url": "https://openrouter.ai/api",
        "model": MODEL,
        "api_key_env": "OPENROUTER_API_KEY",
    }
    base.update(over)
    return base


def _write_env(tmp_path, content: str = "OPENROUTER_API_KEY=sk-or-test-key\n"):
    env_file = tmp_path / ".env"
    env_file.write_text(content)
    return str(env_file)


# ---------- regression & fail-closed validation ----------

def test_cloud_false_still_refuses_public_host_and_plain_api_key():
    with pytest.raises(router.ConfigError):
        router.parse_config({"base_url": "https://openrouter.ai/api", "model": MODEL})
    with pytest.raises(router.ConfigError):
        router.parse_config({
            "base_url": "http://127.0.0.1:18080",
            "model": MODEL,
            "api_key_env": "OPENROUTER_API_KEY",
        })


@pytest.mark.parametrize("url", ["https://openrouter.ai/api", "https://api.openai.com", "https://8.8.8.8"])
def test_cloud_true_allows_https_public_hosts_and_plain_api_key(url):
    cfg = router.parse_config(cloud_cfg(base_url=url))
    assert cfg["cloud"] is True
    assert cfg["api_key_env"] == "OPENROUTER_API_KEY"
    assert cfg["cloud_response_format"] == "json_schema"


def test_cloud_true_requires_api_key_env():
    with pytest.raises(router.ConfigError):
        router.parse_config(cloud_cfg(api_key_env=None))


def test_cloud_true_rejects_non_api_key_env_name():
    with pytest.raises(router.ConfigError):
        router.parse_config(cloud_cfg(api_key_env="TELEGRAM_BOT_TOKEN"))


def test_cloud_true_requires_https_scheme():
    with pytest.raises(router.ConfigError):
        router.parse_config(cloud_cfg(base_url="http://openrouter.ai/api"))


def test_cloud_true_still_refuses_url_credentials():
    with pytest.raises(router.ConfigError):
        router.parse_config(cloud_cfg(base_url="https://user:pw@openrouter.ai/api"))


def test_cloud_true_rejects_gpu_lease_path():
    with pytest.raises(router.ConfigError):
        router.parse_config(cloud_cfg(gpu_lease_path="/tmp/gpu.lease"))


@pytest.mark.parametrize("bad", ["yes", 1, None])
def test_cloud_must_be_bool(bad):
    with pytest.raises(router.ConfigError):
        router.parse_config(cloud_cfg(cloud=bad))


@pytest.mark.parametrize("bad", ["xml", "", None, 123])
def test_cloud_response_format_validated(bad):
    with pytest.raises(router.ConfigError):
        router.parse_config(cloud_cfg(cloud_response_format=bad))


# ---------- lifecycle & completion body ----------

def test_cloud_status_and_wait_ready_make_no_http_calls(tmp_path):
    t = CloudTransport({})
    lease_called = False

    def lease():
        nonlocal lease_called
        lease_called = True
        return True

    r = router.Router({**cloud_cfg(), router.ENV_FILE_KEY: _write_env(tmp_path)},
                      transport=t, gpu_lease=lease)
    assert r.status() == {"state": "ready"}
    assert r.wait_ready(deadline_s=5).outcome == "ok"
    assert t.calls == []
    assert lease_called is False


def test_cloud_complete_omits_chat_template_kwargs_and_uses_json_schema_by_default(tmp_path):
    good = {"items": ["a"]}
    t = CloudTransport({"POST /api/v1/chat/completions": [(200, completion_doc(good, model=MODEL))]})
    clock = FakeClock()
    r = router.Router({**cloud_cfg(), router.ENV_FILE_KEY: _write_env(tmp_path)},
                      transport=t, clock=clock.monotonic, sleep=clock.sleep)
    res = r.complete(MSGS, SCHEMA, schema_name="extract", deadline_s=30)
    assert res.outcome == "ok" and res.data == good
    assert len(t.calls) == 1  # only the POST; no GET /models or GET /slots
    (_, url, body, _, _), = t.posts()
    assert url == "https://openrouter.ai/api/v1/chat/completions"
    assert "chat_template_kwargs" not in body
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"] == SCHEMA
    assert t.headers_seen == [{"Authorization": "Bearer sk-or-test-key"}]


def test_cloud_complete_prompt_mode_omits_response_format_and_still_validates(tmp_path):
    good = {"items": ["b"]}
    t = CloudTransport({"POST /api/v1/chat/completions": [(200, completion_doc(good, model=MODEL))]})
    clock = FakeClock()
    r = router.Router({**cloud_cfg(cloud_response_format="prompt"), router.ENV_FILE_KEY: _write_env(tmp_path)},
                      transport=t, clock=clock.monotonic, sleep=clock.sleep)
    res = r.complete(MSGS, SCHEMA, deadline_s=30)
    assert res.outcome == "ok" and res.data == good
    (_, _, body, _, _), = t.posts()
    assert "chat_template_kwargs" not in body
    assert "response_format" not in body

    bad_t = CloudTransport({"POST /api/v1/chat/completions": [(200, completion_doc('{"wrong": 1}', model=MODEL))]})
    bad_r = router.Router({**cloud_cfg(cloud_response_format="prompt"), router.ENV_FILE_KEY: _write_env(tmp_path)},
                          transport=bad_t, clock=clock.monotonic, sleep=clock.sleep)
    bad_res = bad_r.complete(MSGS, SCHEMA, deadline_s=30)
    assert bad_res.outcome == "invalid_output"


def test_cloud_fallbacks_inherit_cloud_from_primary():
    cfg = router.parse_config(cloud_cfg(fallbacks=[{
        "label": "openai",
        "base_url": "https://api.openai.com",
        "model": "gpt-4o-mini",
        "api_key_env": "OPENAI_API_KEY",
    }]))
    chain = router.chain_configs(cfg)
    assert len(chain) == 2
    assert chain[1][2]["cloud"] is True

    # Fallback under cloud primary still requires its own api_key_env
    with pytest.raises(router.ConfigError):
        router.parse_config(cloud_cfg(fallbacks=[{
            "label": "openai",
            "base_url": "https://api.openai.com",
            "model": "gpt-4o-mini",
        }]))
