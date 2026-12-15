"""Local llama.cpp router client (spec §2, §6, §8). Shared by S3 extraction and S4 judgment.

- Loopback only by default; a non-loopback host must be an IP literal in a private range *and* listed in
  ``allowed_hosts``. DNS names other than ``localhost`` and public addresses are refused unless ``cloud: true``
  is explicitly set (opt-in, fail-closed: requires ``https://``, ``api_key_env``, and no ``gpu_lease_path``).
- JSON-schema-constrained responses (``response_format: json_schema``), validated again client-side by a small
  stdlib validator. Invalid output is an outcome, never an exception.
- Pinned sampler: low temperature (<= 0.5, default 0.2; the router preset's temperature 1 is overridden), bounded
  ``max_tokens``, thinking off by default (``chat_template_kwargs.enable_thinking``).
- Wait-for-busy (§8): before every request poll ``GET /models`` (router model status) and ``GET /slots``. Busy
  (all slots processing), a Dev GPU lease, the configured model still loading, or a *different* model loaded
  -> wait, polling every ``poll_interval_s``, up to the caller's deadline -> ``busy_timeout``. A request is only
  sent when the configured model is loaded (or, if ``allow_load_when_idle``, when no model at all is loaded or
  loading, so nothing can be evicted). This client never calls a load/unload endpoint.
  Residual race: another client could load a different model between the status poll and the POST; the
  window is one round trip and is accepted (documented, not hidden).
- Outcomes: ok | busy_timeout | offline | timeout | http_error | invalid_output | model_missing | error.
  ``complete`` never raises; only construction raises ``ConfigError`` (a config problem, found at load time).
- S14.3 transient offline: an offline poll is re-polled with bounded backoff until the caller's deadline (or the
  optional ``offline_grace_s``); ``complete(..., transport_retries=1)`` re-sends once after a transport error before
  any response, never after one (see ``wait_ready`` / ``complete``).
- Explicit connect and total timeouts on every HTTP call. Records tokens, latency, wait time, resolved model.
- R7 local fallback chain (optional ``fallbacks``): an ordered list of further *local* endpoints (each host must pass
  the same loopback / allow-listed private or CGNAT (100.64.0.0/10) IP-literal rule as ``base_url``; a public or DNS host is a
  ``ConfigError``). The chain is tried in order within the caller's one deadline: an entry is left for the next one
  only when it could not serve the request without having answered it — offline (connect error, RemoteDisconnected,
  non-200 ``/models``) after ``failover_grace_s``, ``model_missing``, a timeout or transport error before any
  response byte, an HTTP 5xx, or 401 / 403 (refused before processing, e.g. a wrong key). A 200 (valid or
  ``invalid_output``), any other 4xx and an error raised after the response status line arrived
  (``ruby_phase = "response"``) are final. A busy / GPU-lease / other-model / loading wait on the *primary* is waited
  on to the deadline (final ``busy_timeout``, as before R7); on a *fallback* entry that is not the last one tried it is
  left for the next entry after ``FALLBACK_BUSY_WAIT_S`` (a LAN fallback host may also serve chat with one slot).
  Requests are non-streaming (``stream: false``), so no partial answer ever reaches a caller; only a parsed,
  schema-valid 200 body is returned as data, and the caller acts on at most that one answer. An entry is skipped when
  its ``context_limit_tokens`` cannot hold the prompt (conservative estimate) plus ``max_tokens``, when its
  ``api_key_env`` names a variable the profile ``.env`` does not set (``api_key_missing``) or a value an HTTP header
  cannot carry (``api_key_unusable``), or — for a request — while the per-process health memory (``health_memory_s``)
  says it was found unreachable (an offline / timed-out entry at once; one that refused with 5xx / 401 / 403 /
  ``model_missing`` after ``HEALTH_STRIKES`` consecutive refusals). Readiness waits re-poll every entry whatever the
  memory says, except a zero-deadline check, and a wait with no offline grace (the dream's model-stage re-wait) polls
  the entries in turn until one is ready or the deadline passes. A zero deadline (``scan_recovery``) gives every entry
  one readiness poll, never a wait. Results carry ``endpoint`` = the label of the entry that ANSWERED (``"primary"``
  for ``base_url``; for a readiness wait, the entry that is ready), ``None`` when none did, and ``attempts`` =
  ``[{endpoint, outcome, error}]`` in chain order (labels, outcomes and error codes only). In chain mode ``sampler``
  carries ``attempts`` and, only when an entry answered, ``endpoint``, so the tick / scan rows record both. Without
  ``fallbacks`` behaviour is unchanged. Fallbacks inherit ``cloud`` from the primary (a cloud chain is all-cloud).
- Beta 6 T3 opt-in local compatible client (``"client": "openai-local"``; the default ``"llama.cpp"`` is the client
  above, unchanged). ``base_url`` must be exactly ``http://127.0.0.1:<port>``; ``fallbacks``, ``allowed_hosts``,
  ``api_key_env`` and ``context_limit_tokens`` must be empty / null, the llama.cpp-only knobs (``top_k``,
  ``enable_thinking``, ``models_path``, ``slots_path``) must stay at their defaults and ``allow_load_when_idle`` must be
  false or unset. Availability is ``GET /v1/models`` (the model or an alias advertised; a llama.cpp router status is
  honoured, nothing is loaded); ``/slots`` is never called. Requests are the plain bounded chat of ``local_chat`` (no
  ``response_format``, tools or thinking switch; the schema is enforced client-side) sent through ``local_transport``
  (fixed numeric loopback, no proxy, redirect, credential or compression; bounded bodies; ``RUBY_NO_NETWORK=1``
  refused before any socket). Because a free slot cannot be proven, :meth:`Router.wait_ready` (the idle gate of the
  judge tick, dream and scan recovery) fails closed with ``busy_timeout`` / ``idle_unprovable``; :meth:`complete` and
  :meth:`Router.wait_available` need availability only. No fallback of any kind exists in this mode.
- Beta 6 model4 explicit Hermes model route (``"client": "hermes"``; see ``hermes_model`` and docs/HERMES-MODEL.md).
  ``router.json`` names only ``model`` and ``hermes: {route, account}`` (reviewed aliases); every URL, host, key, chain,
  lease-path and llama.cpp knob must stay unset. The request goes to an in-memory ``hermes_model.HermesModel`` the
  host injects (``Router(cfg, hermes=...)``); without it, or with a mismatched route / account / model, construction
  is a ``ConfigError``. The llama.cpp and openai-local clients refuse a ``hermes`` binding, so a loopback client can
  never become a remote one. Every request re-checks ``RUBY_NO_NETWORK``, the user's saved choice, the profile's
  Hermes inventory, the consent's scope and the request / token / cost budget before the host is called, and the
  choice and inventory again after it (a revoked answer is discarded). A cloud route takes no GPU lease and no idle
  poll; it refuses any request not declared ``restricted=False`` (WORK / local-only content never leaves).
  ``wait_ready`` stays ``idle_unprovable`` unless the consent explicitly includes ``dream``. A host error is final
  (never re-sent); an answer attributed to another provider or model is ``refused:attribution_mismatch``. Refusals
  are ``error`` / ``refused:<code>``. No fallback of any kind exists in this mode.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import re
import socket
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

from . import win_io

SCHEMA = "ruby-router/v1"
FILE_NAME = "router.json"
OUTCOMES = ("ok", "busy_timeout", "offline", "timeout", "http_error", "invalid_output", "model_missing",
            "budget_exceeded", "error")
MAX_TEMPERATURE = 0.5
MAX_TOKENS_CEILING = 4096
MAX_RESPONSE_BYTES = 2_000_000
# S14.3: an offline poll (connect error, RemoteDisconnected, non-200 /models) is transient: re-poll with this bounded
# backoff (capped by ``poll_interval_s`` and the time left) until the caller's deadline or offline grace runs out.
OFFLINE_BACKOFF_S = (2.0, 4.0, 8.0)
OFFLINE_BACKOFF_MAX_S = 15.0
RESPONSE_PHASE = "response"  # set as ``exc.ruby_phase`` on transport errors raised after a response arrived
LOOPBACK_NAMES = ("localhost",)
# The CGNAT range (used by mesh VPNs) is private in practice but not ``is_private`` in every Python version.
EXTRA_PRIVATE_NETS = (ipaddress.ip_network("100.64.0.0/10"),)

DEFAULTS = {
    "base_url": "http://127.0.0.1:18080",
    "model": None,
    "aliases": [],
    "allowed_hosts": [],
    "connect_timeout_s": 5.0,
    "total_timeout_s": 300.0,
    "poll_interval_s": 30.0,
    "temperature": 0.2,
    "top_p": 0.9,
    "top_k": 20,
    "max_tokens": 1024,
    "enable_thinking": False,
    "allow_load_when_idle": True,
    "models_path": "/models",
    "slots_path": "/slots",
    "gpu_lease_path": None,
    "cloud": False,                 # opt-in HTTPS cloud endpoint (OpenAI / OpenRouter); fail-closed
    "openai_api": False,            # plain OpenAI-compatible API (omit llama.cpp-only fields, honour cloud_response_format)
    "cloud_response_format": "json_schema",  # "json_schema" | "prompt" (prompt omits response_format)
    "lane_guard": "auto",           # "auto" (enforce iff cloud) | "on" (always enforce) | "off" (never enforce)
    "cloud_lanes": ["personal"],    # lanes sent when lane guard is active; validated always
    "budget_usd_month": None,       # float > 0, or None (no monthly spend cap)
    "price_in_per_mtok": 0.0,       # USD per million prompt tokens
    "price_out_per_mtok": 0.0,      # USD per million completion tokens
    "budget_state_file": None,      # path to spend ledger; None -> <data_dir>/router_spend.json
    # R7 (all optional; absent = the pre-R7 single endpoint)
    "api_key_env": None,            # NAME of a profile .env variable sent as ``Authorization: Bearer``; never a value
    "context_limit_tokens": None,   # per-request context of this endpoint; None = not checked
    "failover_grace_s": 10.0,       # offline re-poll before leaving a non-last chain entry
    "health_memory_s": 300.0,       # an entry found unreachable is skipped this long (per process)
    "fallbacks": [],
    "client": "llama.cpp",          # Beta 6 T3: "openai-local" = the opt-in local compatible client (see docstring)
    "hermes": None,                 # Beta 6 model4: {"route", "account"} aliases of the explicit Hermes model choice
}
LEGACY_CLIENT = "llama.cpp"
LOCAL_CLIENT = "openai-local"
HERMES_CLIENT = "hermes"
HERMES_KEYS = ("route", "account")
HERMES_UNSET = ("allowed_hosts", "fallbacks", "aliases", "api_key_env", "context_limit_tokens", "gpu_lease_path")
MAX_HERMES_MESSAGES = 64
MAX_HERMES_REQUEST_BYTES = 262_144
MAX_HERMES_REPLY_CHARS = 262_144
_HERMES_LABEL = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,79}$")
LOCAL_HOST = "127.0.0.1"
# llama.cpp-only knobs the openai-local client never sends or uses; they must stay at their defaults there.
LOCAL_UNUSED = ("top_k", "enable_thinking", "models_path", "slots_path")
PRIMARY_LABEL = "primary"
CLOUD_LANES = ("personal", "business", "work")
MAX_FALLBACKS = 4
FALLBACK_REQUIRED = ("label", "base_url", "model")
FALLBACK_OPTIONAL = ("aliases", "connect_timeout_s", "total_timeout_s", "poll_interval_s", "api_key_env",
                     "context_limit_tokens", "allow_load_when_idle", "shares_primary_gpu", "models_path",
                     "slots_path", "_comment")
_LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
# Only a Hermes provider key name may be named for local configs (never e.g. a bot token): HERMES_PROVIDER_<...>_API_KEY
# Cloud configs (cloud=True) additionally accept a plain <NAME>_API_KEY (e.g. OPENROUTER_API_KEY).
_ENV_NAME_RE = re.compile(r"^HERMES_PROVIDER_[A-Z0-9_]{1,100}_API_KEY$")
_CLOUD_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,100}_API_KEY$")
FALLBACK_BUSY_WAIT_S = 30.0   # a busy / other-model fallback (not the primary, not the last entry) is left after this
HEALTH_STRIKES = 2            # consecutive refusals (5xx / 401 / 403 / model_missing) before an entry is remembered down
# HTTP statuses that mean "not served here": 5xx, and 401 / 403 (refused before any processing, e.g. a wrong key)
_HTTP_FAILOVER = re.compile(r"^http_(5\d\d|401|403)$")
# Prompt-size estimate for ``context_limit_tokens``: UTF-8 bytes / 3 (Qwen tokenizers average ~3.5-4 chars per token
# on Ruby's English / JSON prompts, so this over-estimates) + a per-message template allowance. Over-estimating only
# skips an entry; it never sends a prompt the entry cannot hold.
EST_BYTES_PER_TOKEN = 3
EST_MESSAGE_OVERHEAD = 16


class ConfigError(ValueError):
    pass


@dataclass
class RouterResult:
    outcome: str
    data: object = None
    error: str | None = None
    model: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int | None = None
    wait_ms: int = 0
    polls: int = 0
    wait_reason: str | None = None
    offline_retries: int = 0      # S14.3: offline polls that were retried (transient link drop) before the outcome
    transport_retries: int = 0    # S14.3: completion re-sent after a transport error before any response (<= 1)
    last_error: str | None = None  # S14.3: last offline / transport error seen, even when the outcome is ok
    sampler: dict = field(default_factory=dict)
    endpoint: str | None = None    # R7: label of the chain entry that answered / is ready (None = none, or no chain)
    attempts: list = field(default_factory=list)  # R7: [{endpoint, outcome, error}] in chain order (content-free)

    def record(self) -> dict:
        """Content-free run record (never includes the parsed data)."""
        rec = asdict(self)
        rec.pop("data", None)
        return rec


# ---------- config ----------

def _host_ok(host: str, allowed: list[str]) -> bool:
    h = host.strip("[]").lower()
    if h in LOOPBACK_NAMES:
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False  # DNS names are never allowed (they could resolve anywhere)
    if ip.is_loopback:
        return True
    if _tunnels_public(ip):
        return False
    private = ip.is_private or any(ip in net for net in EXTRA_PRIVATE_NETS)
    return private and not ip.is_global and h in {a.strip("[]").lower() for a in allowed}


def _tunnels_public(ip) -> bool:
    """R7 r2: an IPv6 6to4 (2002::/16) or Teredo (2001::/32) literal embeds an IPv4 address that may be public."""
    return ip.version == 6 and (ip.sixtofour is not None or ip.teredo is not None)


def _env_name_ok(name: str, cloud: bool) -> bool:
    if _ENV_NAME_RE.fullmatch(name):
        return True
    return cloud and bool(_CLOUD_ENV_NAME_RE.fullmatch(name))


def check_url(url: str, allowed_hosts: list[str] | None = None, cloud: bool = False) -> None:
    parts = urlsplit(url)
    if cloud:
        if parts.scheme != "https":
            raise ConfigError(f"cloud router url scheme must be https: {parts.scheme!r}")
    elif parts.scheme not in ("http", "https"):
        raise ConfigError(f"router url scheme must be http(s): {parts.scheme!r}")
    if parts.username or parts.password:
        raise ConfigError("router url must not carry credentials")
    if not parts.hostname:
        raise ConfigError("router url has no host")
    if cloud:
        return
    for a in allowed_hosts or []:
        try:
            ip = ipaddress.ip_address(str(a).strip("[]"))
        except ValueError as exc:
            raise ConfigError(f"allowed_hosts must be IP literals: {a!r}") from exc
        if not (ip.is_loopback or ip.is_private or any(ip in n for n in EXTRA_PRIVATE_NETS)) or ip.is_global \
                or _tunnels_public(ip):
            raise ConfigError(f"allowed_hosts must be private addresses: {a!r}")
    if not _host_ok(parts.hostname, list(allowed_hosts or [])):
        raise ConfigError(f"router host {parts.hostname!r} is not loopback or an allow-listed private address")


def _num(cfg: dict, key: str, lo: float, hi: float) -> None:
    v = cfg[key]
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
        raise ConfigError(f"{key} must be a number in [{lo}, {hi}]: {v!r}")


def allowed_lanes(cfg: dict | None) -> set[str] | None:
    """Lanes permitted when the lane guard is active, or ``None`` (no restriction).

    ``lane_guard`` modes:
    - ``"auto"`` (default): enforce ``cloud_lanes`` iff ``cloud`` is true.
    - ``"on"``: always enforce ``cloud_lanes`` (e.g. loopback proxy to a third-party model).
    - ``"off"``: never enforce.
    """
    if not cfg:
        return None
    mode = cfg.get("lane_guard", DEFAULTS["lane_guard"])
    if mode == "on" or (cfg.get("cloud") and mode != "off"):
        return set(cfg.get("cloud_lanes", DEFAULTS["cloud_lanes"]))
    return None


def parse_config(doc) -> dict:
    if not isinstance(doc, dict):
        raise ConfigError("router config must be an object")
    if doc.get("schema", SCHEMA) != SCHEMA:
        raise ConfigError(f"schema must be {SCHEMA}")
    unknown = set(doc) - set(DEFAULTS) - {"schema", "_comment"}
    if unknown:
        raise ConfigError(f"unknown router config keys: {sorted(unknown)}")
    cfg = {**DEFAULTS, **{k: v for k, v in doc.items() if k not in ("schema", "_comment")}}
    if not isinstance(cfg["model"], str) or not cfg["model"].strip():
        raise ConfigError("router model is required (exact id the router advertises)")
    if not isinstance(cfg["aliases"], list) or not all(isinstance(a, str) for a in cfg["aliases"]):
        raise ConfigError("aliases must be a list of strings")
    if not isinstance(cfg["allowed_hosts"], list):
        raise ConfigError("allowed_hosts must be a list")
    for key in ("enable_thinking", "allow_load_when_idle", "cloud", "openai_api"):
        if not isinstance(cfg[key], bool):
            raise ConfigError(f"{key} must be a boolean")
    cfg["base_url"] = str(cfg["base_url"]).rstrip("/")
    check_url(cfg["base_url"], cfg["allowed_hosts"], cloud=cfg["cloud"])
    _num(cfg, "temperature", 0.0, MAX_TEMPERATURE)
    _num(cfg, "top_p", 0.05, 1.0)
    _num(cfg, "top_k", 1, 200)
    _num(cfg, "max_tokens", 16, MAX_TOKENS_CEILING)
    _num(cfg, "connect_timeout_s", 0.1, 60)
    _num(cfg, "total_timeout_s", 1, 3600)
    _num(cfg, "poll_interval_s", 0.01, 600)
    for key in ("models_path", "slots_path"):
        if not isinstance(cfg[key], str) or not cfg[key].startswith("/"):
            raise ConfigError(f"{key} must be an absolute path")
    if cfg["cloud_response_format"] not in ("json_schema", "prompt"):
        raise ConfigError(f"cloud_response_format must be 'json_schema' or 'prompt': {cfg['cloud_response_format']!r}")
    if cfg["lane_guard"] not in ("auto", "on", "off"):
        raise ConfigError(f"lane_guard must be 'auto', 'on', or 'off': {cfg['lane_guard']!r}")
    lanes = cfg["cloud_lanes"]
    if not isinstance(lanes, list) or not all(isinstance(x, str) and x in CLOUD_LANES for x in lanes):
        raise ConfigError(f"cloud_lanes must be a list of lane names from {CLOUD_LANES}: {lanes!r}")
    if cfg["cloud"] and cfg["gpu_lease_path"] is not None:
        raise ConfigError("gpu_lease_path cannot be set when cloud is true")
    if cfg["cloud"] and cfg["api_key_env"] is None:
        raise ConfigError("api_key_env is required when cloud is true")
    if cfg["api_key_env"] is not None and (not isinstance(cfg["api_key_env"], str)
                                           or not _env_name_ok(cfg["api_key_env"], cfg["cloud"])):
        raise ConfigError("api_key_env must be a provider key NAME (HERMES_PROVIDER_..._API_KEY) or null")
    if cfg["context_limit_tokens"] is not None:
        v = cfg["context_limit_tokens"]
        if isinstance(v, bool) or not isinstance(v, int) or not 1024 <= v <= 2_097_152:
            raise ConfigError(f"context_limit_tokens must be an integer in [1024, 2097152] or null: {v!r}")
    _num(cfg, "failover_grace_s", 0, 600)
    _num(cfg, "health_memory_s", 0, 3600)
    if cfg["client"] not in (LEGACY_CLIENT, LOCAL_CLIENT, HERMES_CLIENT):
        raise ConfigError(f"client must be {LEGACY_CLIENT!r}, {LOCAL_CLIENT!r} or {HERMES_CLIENT!r}")
    if cfg["client"] == HERMES_CLIENT:
        _check_hermes(doc, cfg)
    elif cfg["hermes"] is not None:
        raise ConfigError(f"hermes is only used by the {HERMES_CLIENT} client")
    if cfg["client"] == LOCAL_CLIENT:
        _check_local(doc, cfg)
    cap = cfg["budget_usd_month"]
    if cap is not None:
        if isinstance(cap, bool) or not isinstance(cap, (int, float)) or not math.isfinite(cap) or cap <= 0:
            raise ConfigError(f"budget_usd_month must be a positive number or null: {cap!r}")
    for key in ("price_in_per_mtok", "price_out_per_mtok"):
        v = cfg[key]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise ConfigError(f"{key} must be a non-negative number: {v!r}")
    bsf = cfg["budget_state_file"]
    if bsf is not None and (not isinstance(bsf, str) or not bsf.strip()):
        raise ConfigError(f"budget_state_file must be a non-empty string or null: {bsf!r}")
    cfg["fallbacks"] = _parse_fallbacks(cfg)
    return cfg


def local_port(base_url: str) -> int:
    """The port of an exact ``http://127.0.0.1:<port>`` base URL; ``ConfigError`` for anything else."""
    parts = urlsplit(base_url)
    try:
        port = parts.port
    except ValueError:
        port = None
    if parts.scheme != "http" or port is None or not 1 <= port <= 65535 \
            or parts.netloc != f"{LOCAL_HOST}:{port}" or parts.path or parts.query or parts.fragment:
        raise ConfigError(f"{LOCAL_CLIENT} base_url must be exactly http://{LOCAL_HOST}:<port>")
    return port


def _check_local(doc: dict, cfg: dict) -> None:
    """Strict rules for the opt-in openai-local client (see the module docstring). Idempotent on a parsed config."""
    port = local_port(cfg["base_url"])
    if cfg["fallbacks"] != []:
        raise ConfigError(f"{LOCAL_CLIENT} has no fallbacks (no remote or other-endpoint fallback)")
    if cfg["allowed_hosts"] != []:
        raise ConfigError(f"{LOCAL_CLIENT} allows no other hosts")
    if cfg["api_key_env"] is not None:
        raise ConfigError(f"{LOCAL_CLIENT} sends no credentials (api_key_env must be null)")
    if cfg["context_limit_tokens"] is not None:
        raise ConfigError(f"{LOCAL_CLIENT} does not use context_limit_tokens")
    for key in LOCAL_UNUSED:
        if cfg[key] != DEFAULTS[key] or type(cfg[key]) is not type(DEFAULTS[key]):
            raise ConfigError(f"{key} is not used by the {LOCAL_CLIENT} client; leave it unset")
    if doc.get("allow_load_when_idle", False) is not False:
        raise ConfigError(f"allow_load_when_idle must be false or unset: the {LOCAL_CLIENT} client never loads")
    cfg["allow_load_when_idle"] = False
    from . import local_chat  # local import keeps router importable on its own
    try:
        local_chat.build_request(port=port, model=cfg["model"], messages=[{"role": "user", "content": "x"}],
                                 max_tokens=int(cfg["max_tokens"]), temperature=cfg["temperature"],
                                 top_p=cfg["top_p"])
    except ValueError:
        raise ConfigError(f"model id is not accepted by the {LOCAL_CLIENT} client") from None


def _check_hermes(doc: dict, cfg: dict) -> None:
    """Strict rules for the explicit Hermes model route (see the module docstring). Idempotent on a parsed config."""
    h = cfg["hermes"]
    if not isinstance(h, dict) or set(h) != set(HERMES_KEYS) \
            or not all(isinstance(h[k], str) and _HERMES_LABEL.fullmatch(h[k]) for k in HERMES_KEYS):
        raise ConfigError(f"{HERMES_CLIENT} needs hermes: {{route, account}} reviewed aliases")
    if cfg["base_url"] != DEFAULTS["base_url"]:
        raise ConfigError(f"{HERMES_CLIENT} takes no URL: the host owns routing")
    for key in HERMES_UNSET + LOCAL_UNUSED:
        if cfg[key] != DEFAULTS[key] or type(cfg[key]) is not type(DEFAULTS[key]):
            raise ConfigError(f"{key} is not used by the {HERMES_CLIENT} client; leave it unset")
    if doc.get("allow_load_when_idle", False) is not False:
        raise ConfigError(f"allow_load_when_idle must be false or unset: the {HERMES_CLIENT} client never loads")
    cfg["allow_load_when_idle"] = False
    cfg["hermes"] = dict(h)


def _hermes_only(*_a, **_k):
    """The HTTP transport slot of a hermes Router: never used, and refuses if it ever were."""
    raise ConnectionRefusedError("hermes client: direct transport disabled")


def _hermes_messages_ok(messages) -> bool:
    if not isinstance(messages, list) or not 1 <= len(messages) <= MAX_HERMES_MESSAGES:
        return False
    size = 0
    for m in messages:
        if not isinstance(m, dict) or set(m) != {"role", "content"} \
                or m["role"] not in ("system", "user", "assistant") or not isinstance(m["content"], str):
            return False
        size += len(m["content"].encode("utf-8"))
    return size <= MAX_HERMES_REQUEST_BYTES


def _parse_fallbacks(cfg: dict) -> list[dict]:
    """R7: validate the ordered ``fallbacks`` list strictly. Each entry becomes a full single-endpoint config (the
    primary's sampler, lease path and allow-list; its own url / model / timeouts / key name / context limit) that is
    parsed again by :func:`parse_config`, so every host rule of ``base_url`` applies to every entry."""
    raw = cfg["fallbacks"]
    if not isinstance(raw, list):
        raise ConfigError("fallbacks must be a list")
    if len(raw) > MAX_FALLBACKS:
        raise ConfigError(f"at most {MAX_FALLBACKS} fallbacks")
    out, labels, targets = [], {PRIMARY_LABEL}, {(cfg["base_url"], cfg["model"])}
    for i, e in enumerate(raw):
        where = f"fallbacks[{i}]"
        if not isinstance(e, dict):
            raise ConfigError(f"{where} must be an object")
        unknown = set(e) - set(FALLBACK_REQUIRED) - set(FALLBACK_OPTIONAL)
        if unknown:
            raise ConfigError(f"unknown {where} keys: {sorted(unknown)}")
        missing = [k for k in FALLBACK_REQUIRED if k not in e]
        if missing:
            raise ConfigError(f"{where} missing {missing}")
        label = e["label"]
        if not isinstance(label, str) or not _LABEL_RE.fullmatch(label) or label in labels:
            raise ConfigError(f"{where}.label must be a unique lowercase label (not {PRIMARY_LABEL!r}): {label!r}")
        labels.add(label)
        if not isinstance(e["base_url"], str):
            raise ConfigError(f"{where}.base_url must be a string")
        url = e["base_url"].rstrip("/")
        parts = urlsplit(url)
        if parts.path or parts.query or parts.fragment:
            raise ConfigError(f"{where}.base_url must be scheme://host:port only (the router adds /v1/...): {url!r}")
        shares = e.get("shares_primary_gpu", True)
        if not isinstance(shares, bool):
            raise ConfigError(f"{where}.shares_primary_gpu must be a boolean")
        entry = {**e, "base_url": url, "shares_primary_gpu": shares}
        try:
            sub = _entry_cfg(cfg, entry)
        except ConfigError as exc:
            raise ConfigError(f"{where}: {exc}") from None
        for key in ("connect_timeout_s", "total_timeout_s"):
            if sub[key] > cfg[key]:   # keeps every caller's lease / fire bound (one POST may overrun a deadline)
                raise ConfigError(f"{where}.{key} must not exceed the primary's {key}")
        if (sub["base_url"], sub["model"]) in targets:
            raise ConfigError(f"{where} repeats an earlier endpoint + model")
        targets.add((sub["base_url"], sub["model"]))
        out.append(entry)
    return out


def _entry_cfg(cfg: dict, entry: dict) -> dict:
    """A fallback entry as a full single-endpoint config: the primary's sampler, lease path, ``allowed_hosts``,
    ``cloud``, and ``cloud_response_format`` (so a cloud chain is all-cloud), with the entry's url / model /
    aliases / timeouts / key name / context limit. Parsed by :func:`parse_config`.
    ``aliases`` are the entry's own (none unless set): the primary's model aliases name another server's ids."""
    sub = {k: v for k, v in cfg.items() if k not in ("fallbacks", "api_key_env", "context_limit_tokens", "aliases")}
    sub.update({k: v for k, v in entry.items() if k not in ("label", "shares_primary_gpu", "_comment")})
    sub["fallbacks"] = []
    return parse_config(sub)


def chain_configs(cfg: dict) -> list[tuple[str, bool, dict]]:
    """[(label, shares_primary_gpu, single-endpoint cfg)] for a parsed config, primary first."""
    out = [(PRIMARY_LABEL, True, {**cfg, "fallbacks": []})]
    return out + [(e["label"], e["shares_primary_gpu"], _entry_cfg(cfg, e)) for e in cfg["fallbacks"]]


def load_config(data_dir: Path) -> dict:
    """``router.json`` in the data dir. Missing or invalid -> ConfigError (callers record ``config_invalid``)."""
    path = data_dir / FILE_NAME
    if not path.exists():
        raise ConfigError("router.json missing")
    try:
        doc = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"router.json unreadable: {type(exc).__name__}") from exc
    cfg = parse_config(doc)
    # R7: where ``api_key_env`` names are looked up — the profile ``.env`` (the data dir's parent, as
    # ``paths.profile_home``), read with ``sender.read_env`` exactly like the Telegram token. Not a router.json key.
    cfg[ENV_FILE_KEY] = str(Path(data_dir).expanduser().parent / ".env")
    cfg[BUDGET_STATE_FILE_KEY] = str(Path(data_dir).expanduser() / "router_spend.json")
    return cfg


ENV_FILE_KEY = "_env_file"
BUDGET_STATE_FILE_KEY = "_budget_state_file"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _month_key(now: datetime) -> str:
    dt = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m")


def budget_ledger_path(cfg: dict, default_file: str | None = None) -> Path | None:
    """Resolve the monthly spend ledger path from config or ``load_config``'s private default."""
    raw = cfg.get("budget_state_file")
    if raw is not None:
        return Path(raw).expanduser()
    if default_file is not None:
        return Path(default_file)
    return None


def _read_ledger_doc(path: Path) -> dict:
    """Read and parse the spend ledger JSON. Missing file -> ``{}``. Corrupt / link -> ``ValueError``."""
    if win_io.is_link(path):
        raise ValueError("budget_state_error")
    try:
        fd = win_io.open_file(path, os.O_RDONLY)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ValueError("budget_state_error") from exc
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read()
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("budget_state_error") from exc
    if not isinstance(doc, dict):
        raise ValueError("budget_state_error")
    return doc


def _month_entry(doc: dict, month: str) -> dict:
    raw = doc.get(month)
    if raw is None:
        return {"usd": 0.0, "in": 0, "out": 0, "calls": 0}
    if not isinstance(raw, dict):
        raise ValueError("budget_state_error")
    usd = raw.get("usd", 0.0)
    if isinstance(usd, bool) or not isinstance(usd, (int, float)) or not math.isfinite(usd) or usd < 0:
        raise ValueError("budget_state_error")
    out = {"usd": float(usd)}
    for k in ("in", "out", "calls"):
        v = raw.get(k, 0)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ValueError("budget_state_error")
        out[k] = v
    return out


def read_spend(cfg: dict, *, now: datetime | None = None,
               default_file: str | None = None) -> tuple[dict | None, str | None]:
    """Read current UTC month spend from the ledger. Returns ``(entry, error_code)``."""
    path = budget_ledger_path(cfg, default_file)
    if path is None:
        return None, "budget_state_error"
    month = _month_key(now or _utc_now())
    try:
        doc = _read_ledger_doc(path)
        return _month_entry(doc, month), None
    except ValueError:
        return None, "budget_state_error"


# ---------- JSON schema subset validator (stdlib) ----------

_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}


def _type_ok(value, t: str) -> bool:
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, _TYPES[t])


def validate(value, schema: dict, path: str = "$") -> list[str]:
    """Validate the subset Ruby uses: type (or list), enum, required, properties, additionalProperties: false,
    items, maxItems, minLength/maxLength, minimum/maximum. Returns error strings (empty = valid)."""
    errs: list[str] = []
    t = schema.get("type")
    if t is not None:
        types = t if isinstance(t, list) else [t]
        if not any(_type_ok(value, x) for x in types):
            return [f"{path}: expected {t}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{path}: not in enum"]
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in value:
                errs.append(f"{path}: missing {req}")
        if schema.get("additionalProperties") is False:
            errs += [f"{path}: unexpected {k}" for k in value if k not in props]
        for k, sub in props.items():
            if k in value:
                errs += validate(value[k], sub, f"{path}.{k}")
    elif isinstance(value, list):
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errs.append(f"{path}: too many items")
        if "items" in schema:
            for i, item in enumerate(value):
                errs += validate(item, schema["items"], f"{path}[{i}]")
    elif isinstance(value, str):
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errs.append(f"{path}: too long")
        if "minLength" in schema and len(value) < schema["minLength"]:
            errs.append(f"{path}: too short")
    elif _type_ok(value, "number"):
        if "minimum" in schema and value < schema["minimum"]:
            errs.append(f"{path}: below minimum")
        if "maximum" in schema and value > schema["maximum"]:
            errs.append(f"{path}: above maximum")
    return errs


_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.S)


def parse_content(content) -> object:
    if not isinstance(content, str):
        raise ValueError("no content")
    text = _THINK.sub("", content).strip()
    m = _FENCE.match(text)
    if m:
        text = m.group(1)
    return json.loads(text)


# ---------- transport ----------

def http_transport(method: str, url: str, body: dict | None, connect_timeout: float, total_timeout: float,
                   headers: dict | None = None):
    """Stdlib HTTP with a separate connect timeout; the socket timeout after connect is the remaining total.
    Returns ``(status, parsed_json_or_None)``; network errors raise OSError subclasses. S14.3: an error raised after
    the response status line arrived is tagged ``exc.ruby_phase = "response"`` so a caller never re-sends a request the
    server already answered; untagged errors happened before the first response byte. R7: ``headers`` (only an
    ``Authorization`` header from ``api_key_env``) is passed only when an endpoint names a key."""
    parts = urlsplit(url)
    extra_headers = headers
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    start = time.monotonic()
    conn = cls(parts.hostname, parts.port, timeout=connect_timeout)
    responded = False
    try:
        conn.connect()
        conn.sock.settimeout(max(0.1, total_timeout - (time.monotonic() - start)))
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        payload = json.dumps(body).encode() if body is not None else None
        headers = {"Accept": "application/json", "User-Agent": "Ruby-local/0.3"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        responded = True
        raw = resp.read(MAX_RESPONSE_BYTES + 1)
        if time.monotonic() - start > total_timeout:
            raise socket.timeout("total timeout")
        if len(raw) > MAX_RESPONSE_BYTES:
            return 413, None
        try:
            return resp.status, json.loads(raw.decode("utf-8") or "null")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return resp.status, None
    except OSError as exc:
        if responded:
            try:
                setattr(exc, "ruby_phase", RESPONSE_PHASE)
            except AttributeError:  # pragma: no cover — an exception type without a __dict__
                pass
        raise
    finally:
        conn.close()


def file_gpu_lease(path):
    from .gpulease import held  # local import keeps router importable on its own

    p = Path(path).expanduser()
    return lambda: held(p)


# ---------- client ----------

def estimate_prompt_tokens(messages: list) -> int:
    """Conservative token estimate of a chat prompt (see ``EST_BYTES_PER_TOKEN``); content is measured, never kept."""
    total = 0
    for m in messages or []:
        content = m.get("content") if isinstance(m, dict) else m
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        total += len(text.encode("utf-8"))
    return -(-total // EST_BYTES_PER_TOKEN) + EST_MESSAGE_OVERHEAD * len(messages or [])


def _resolve_key(env_file, name):
    """-> (value or None, problem or None). The NAME comes from router.json; the value only from the profile ``.env``
    (the same parser and file as the Telegram token). The value lives only in the client and the Authorization header.
    ``api_key_missing``: not set (or the file unreadable); ``api_key_unusable``: a value an HTTP header cannot carry
    (not printable Latin-1), so the entry is skipped instead of failing inside the request. The value is never
    returned in a problem or an error."""
    if not name:
        return None, None
    if not env_file:
        return None, "api_key_missing"
    from .sender import read_env  # local import keeps router importable on its own
    try:
        value = read_env(Path(env_file)).get(name)
    except (OSError, UnicodeDecodeError):
        return None, "api_key_missing"
    if not isinstance(value, str) or not value.strip():
        return None, "api_key_missing"
    if not all(0x20 <= ord(ch) <= 0xFF and ord(ch) != 0x7F for ch in value):
        return None, "api_key_unusable"
    return value, None


class HealthMemory:
    """R7: per-process memory of chain entries found unreachable, so one fire pays an entry's connect timeout / grace
    once, not on every model call. Keyed by (base_url, model); entries expire after ``health_memory_s``. An unreachable
    entry (offline after its grace, or a timeout before any response) is remembered at once; one that refused (5xx,
    401 / 403, ``model_missing``) only after ``HEALTH_STRIKES`` consecutive refusals, so a single 503 from a healthy
    relay does not send the next 5 minutes of calls elsewhere. Any usable answer / readiness clears the count."""

    def __init__(self):
        self._down: dict = {}
        self._strikes: dict = {}

    def is_down(self, key, now: float) -> bool:
        until = self._down.get(key)
        return until is not None and now < until

    def mark_down(self, key, now: float, ttl: float) -> None:
        if ttl > 0:
            self._down[key] = now + ttl

    def failed(self, key, now: float, ttl: float, *, unreachable: bool) -> None:
        self._strikes[key] = self._strikes.get(key, 0) + 1
        if unreachable or self._strikes[key] >= HEALTH_STRIKES:
            self.mark_down(key, now, ttl)

    def mark_up(self, key) -> None:
        self._down.pop(key, None)
        self._strikes.pop(key, None)


_PROCESS_HEALTH = HealthMemory()  # shared by every Router of one process on the real clock (tick: judge + scan)


def _local_only(*_a, **_k):
    """The llama.cpp transport slot of an openai-local Router: never used, and refuses if it ever were."""
    raise ConnectionRefusedError("openai-local client: llama.cpp transport disabled")


def _strict_json(raw):
    """Bytes -> JSON value with no duplicate keys or NaN / Infinity; ``None`` for anything else."""
    def pairs(items):
        out = {}
        for k, v in items:
            if k in out:
                raise ValueError("duplicate key")
            out[k] = v
        return out

    def no_constant(_name):
        raise ValueError("non-finite number")

    if type(raw) is not bytes:
        return None
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=no_constant)
    except ValueError:
        return None


def _fails_over(res: RouterResult) -> bool:
    """Leave this entry for the next one? Only when it could not serve the request and did not answer it."""
    if getattr(res, "_after_response", False):
        return False
    if res.outcome in ("offline", "timeout", "model_missing"):
        return True
    return res.outcome == "http_error" and bool(_HTTP_FAILOVER.match(res.error or ""))


class Router:
    def __init__(self, cfg: dict, *, transport=None, clock=time.monotonic, sleep=time.sleep, gpu_lease=None,
                 health: HealthMemory | None = None, local_transport=None, hermes=None, utc_now=None):
        cfg = dict(cfg)
        env_file = cfg.pop(ENV_FILE_KEY, None)   # set by load_config only; never a router.json key
        budget_file = cfg.pop(BUDGET_STATE_FILE_KEY, None)
        self.cfg = parse_config(cfg)
        # Beta 6 T3: the opt-in openai-local client has its own raw-bytes loopback transport and never the llama.cpp
        # one (so an injected legacy transport cannot carry its requests anywhere else).
        self.local = self.cfg["client"] == LOCAL_CLIENT
        self.port = None
        self.local_transport = None
        self.hermes = None
        if self.cfg["client"] == HERMES_CLIENT:
            # Beta 6 model4: only the injected, in-memory host capability; never a transport, URL or key
            from .hermes_model import HermesModel  # local import keeps router importable on its own
            if transport is not None or local_transport is not None:
                raise ConfigError(f"the {HERMES_CLIENT} client takes no transport")
            if not isinstance(hermes, HermesModel):
                raise ConfigError(f"the {HERMES_CLIENT} client needs the host's HermesModel capability")
            c = hermes.consent
            if (c.route.key, c.account, c.model) != (self.cfg["hermes"]["route"], self.cfg["hermes"]["account"],
                                                     self.cfg["model"]):
                raise ConfigError("router.json and the Hermes model consent name different choices")
            self.hermes = hermes
            transport = _hermes_only
            if hermes.location == "cloud":
                gpu_lease = lambda: False   # noqa: E731 — a cloud route has no GPU or slot requirement
        elif hermes is not None:
            raise ConfigError(f"a hermes route is only used by the {HERMES_CLIENT} client")
        if self.local:
            if transport is not None:
                raise ConfigError(f"the {LOCAL_CLIENT} client takes local_transport, not transport")
            from . import local_transport as _lt  # local import keeps router importable on its own
            self.port = local_port(self.cfg["base_url"])
            self.local_transport = local_transport or _lt.request
            transport = _local_only
        elif local_transport is not None:
            raise ConfigError(f"local_transport is only used by the {LOCAL_CLIENT} client")
        self.transport = transport or http_transport
        self.clock = clock
        self.sleep = sleep
        self.utc_now = utc_now or _utc_now
        self._budget_file = budget_ledger_path(self.cfg, budget_file)
        if gpu_lease is None and self.cfg.get("gpu_lease_path"):
            gpu_lease = file_gpu_lease(Path(self.cfg["gpu_lease_path"]).expanduser())
        self.gpu_lease = gpu_lease or (lambda: False)
        self.names = {self.cfg["model"], *self.cfg["aliases"]}
        # R7
        self.label = PRIMARY_LABEL
        self.health_key = (self.cfg["base_url"], self.cfg["model"])
        self._bearer, self.key_problem = _resolve_key(env_file, self.cfg["api_key_env"])
        self.key_missing = self.key_problem is not None
        self.health = health if health is not None else (_PROCESS_HEALTH if clock is time.monotonic
                                                         else HealthMemory())
        self.chain: list[tuple[str, "Router"]] = []
        self.answered: dict[str, int] = {}   # R7 r2: chain completions per answering label ("none") — rubyctl bench
        if self.cfg["fallbacks"]:
            for label, shares, sub in chain_configs(self.cfg):
                if env_file:
                    sub[ENV_FILE_KEY] = env_file
                if budget_file:
                    sub[BUDGET_STATE_FILE_KEY] = budget_file
                # GPU lease per endpoint: an entry on the primary's GPU (shares_primary_gpu, the default) waits on the
                # same lease; an entry on another GPU ignores it (it has no lease of its own).
                lease = self.gpu_lease if shares else (lambda: False)
                ep = Router(sub, transport=self.transport, clock=clock, sleep=sleep, gpu_lease=lease,
                            health=self.health, utc_now=self.utc_now)
                ep.label = label
                self.chain.append((label, ep))

    @property
    def sampler(self) -> dict:
        c = self.cfg
        if self.hermes is not None:   # content-free: aliases and location only, never the account or a binding
            return {"client": HERMES_CLIENT, "route": c["hermes"]["route"], "location": self.hermes.location,
                    "temperature": c["temperature"], "max_tokens": c["max_tokens"]}
        if self.local:   # what the openai-local client actually sends
            return {"client": LOCAL_CLIENT, "temperature": c["temperature"], "top_p": c["top_p"],
                    "max_tokens": c["max_tokens"]}
        return {"temperature": c["temperature"], "top_p": c["top_p"], "top_k": c["top_k"],
                "max_tokens": c["max_tokens"], "enable_thinking": c["enable_thinking"]}

    def _local(self, method: str, body, connect_timeout: float, total_timeout: float):
        """One openai-local exchange -> ``(status, raw)``. A transport that breaks the contract is a transport error
        tagged as answered (never re-sent)."""
        from .local_transport import PATHS  # local import keeps router importable on its own
        out = self.local_transport(method, self.port, PATHS[method], body, connect_timeout, total_timeout)
        if not (isinstance(out, tuple) and len(out) == 2 and type(out[0]) is int and type(out[1]) is bytes):
            exc = ConnectionError("transport_contract")
            setattr(exc, "ruby_phase", RESPONSE_PHASE)
            raise exc
        return out

    def _local_status(self) -> dict:
        """openai-local poll: ``GET /v1/models`` only. ``available`` = the model (or an alias) is advertised and, when a
        llama.cpp router status is present, loaded; a free slot is never assumed."""
        from .local_transport import NetworkRefused  # local import keeps router importable on its own
        c = self.cfg
        try:
            code, raw = self._local("GET", None, c["connect_timeout_s"],
                                    min(c["connect_timeout_s"] * 2, c["total_timeout_s"]))
        except OSError as exc:
            return {"state": "offline", "error": "no_network" if isinstance(exc, NetworkRefused) else "connect"}
        if code != 200:
            return {"state": "offline", "error": f"models_http_{code}"}
        doc = _strict_json(raw)
        if not isinstance(doc, dict) or not isinstance(doc.get("data"), list):
            return {"state": "offline", "error": "models_invalid"}
        entries = [e for e in doc["data"] if isinstance(e, dict) and isinstance(e.get("id"), str)]
        mine = [e for e in entries if e["id"] in self.names]
        if not mine:
            return {"state": "missing"}

        def st(e):
            s = e.get("status")
            if isinstance(s, dict):
                s = s.get("value")
            return s if isinstance(s, str) else None

        if self.gpu_lease():
            return {"state": "gpu_lease"}
        if all(st(e) is None for e in entries):   # a plain compatible server: advertised = available
            return {"state": "available"}
        states = [st(e) for e in mine]
        if "loaded" in states:
            return {"state": "available"}
        if "loading" in states:
            return {"state": "loading"}
        if any(st(e) in ("loaded", "loading") for e in entries if e["id"] not in self.names):
            return {"state": "other_model"}
        return {"state": "idle"}   # not loaded: this client never triggers a load

    def wait_available(self, deadline_s: float, offline_grace_s: float | None = None) -> RouterResult:
        """Beta 6 T3: wait until a request may be sent, without claiming a free slot. openai-local: the model is
        advertised (and loaded, when a router status says so) and the GPU lease is free. llama.cpp client: exactly
        :meth:`wait_ready` (legacy parity). hermes: every pre-request check, no idle claim."""
        if not self.local and self.hermes is None:
            return self.wait_ready(deadline_s, offline_grace_s)
        return self._wait_one(deadline_s, offline_grace_s, need_idle=False)

    def _send(self, method: str, url: str, body, connect_timeout: float, total_timeout: float):
        if self._bearer is None:   # no key named: the pre-R7 call, byte for byte
            return self.transport(method, url, body, connect_timeout, total_timeout)
        return self.transport(method, url, body, connect_timeout, total_timeout,
                              headers={"Authorization": "Bearer " + self._bearer})

    def _get(self, path: str, query: str = ""):
        url = self.cfg["base_url"] + path + (f"?{query}" if query else "")
        return self._send("GET", url, None, self.cfg["connect_timeout_s"],
                          min(self.cfg["connect_timeout_s"] * 2, self.cfg["total_timeout_s"]))

    def status(self) -> dict:
        """One poll. ``state``: ready | busy | gpu_lease | other_model | loading | idle | missing | offline
        (openai-local: ``available`` instead of ready / busy, which it cannot tell apart; hermes: ``available``,
        ``gpu_lease`` for a local route, or ``refused`` with a content-free code)."""
        if self.cfg["cloud"]:
            return {"state": "ready"}
        if self.hermes is not None:
            why = self.hermes.refusal()
            if why:
                return {"state": "refused", "error": why}
            return {"state": "gpu_lease"} if self.gpu_lease() else {"state": "available"}
        if self.local:
            return self._local_status()
        try:
            code, doc = self._get(self.cfg["models_path"])
        except OSError:
            return {"state": "offline", "error": "connect"}
        if code != 200 or not isinstance(doc, dict) or not isinstance(doc.get("data"), list):
            return {"state": "offline", "error": f"models_http_{code}"}
        entries = [e for e in doc["data"] if isinstance(e, dict) and isinstance(e.get("id"), str)]
        mine = [e for e in entries if e["id"] in self.names]
        if not mine:
            return {"state": "missing"}

        def st(e):
            s = e.get("status")
            if isinstance(s, dict):
                s = s.get("value")
            return s if isinstance(s, str) else None

        if all(st(e) is None for e in entries):  # single-model llama-server: no router status at all
            mine_state = "loaded"
        else:
            states = [st(e) for e in mine]
            mine_state = "loaded" if "loaded" in states else ("loading" if "loading" in states else "unloaded")
        others_active = any(st(e) in ("loaded", "loading") for e in entries if e["id"] not in self.names)
        if self.gpu_lease():
            return {"state": "gpu_lease"}
        if mine_state == "loaded":
            return {"state": "busy"} if self._slots_busy(mine) else {"state": "ready"}
        if mine_state == "loading":
            return {"state": "loading"}
        if others_active:
            return {"state": "other_model"}
        return {"state": "ready"} if self.cfg["allow_load_when_idle"] else {"state": "idle"}

    def _slots_busy(self, mine: list[dict]) -> bool:
        try:
            code, doc = self._get(self.cfg["slots_path"], "model=" + quote(mine[0]["id"], safe=""))
        except OSError:
            return False  # slot state unknown: the server queues the request itself
        if code != 200 or not isinstance(doc, list) or not doc:
            return False
        return all(isinstance(s, dict) and bool(s.get("is_processing")) for s in doc)

    def wait_ready(self, deadline_s: float, offline_grace_s: float | None = None) -> RouterResult:
        """Single endpoint: :meth:`_wait_one`. R7 chain: the first entry (in order, skipping an unusable key) that
        becomes ready; a busy / leased primary is waited on (no failover). A readiness wait re-polls every entry even
        when the health memory remembers it down (except with a zero deadline); with ``offline_grace_s=None`` (wait up
        to the deadline) the entries are polled in turn until one is ready or the deadline passes (see _run_chain).
        hermes: idle cannot be proven, so this idle gate opens only for a consent that explicitly includes ``dream``."""
        if self.hermes is not None:
            return self._wait_one(deadline_s, offline_grace_s, need_idle="dream" not in self.hermes.consent.scopes)
        if self.chain:
            end = self.clock() + max(0.0, float(deadline_s))
            return self._run_chain(end, offline_grace_s, None,
                                   lambda ep, left, grace, cap: ep._wait_one(left, grace, cap), request=False)
        return self._wait_one(deadline_s, offline_grace_s)

    def _wait_one(self, deadline_s: float, offline_grace_s: float | None = None,
                  busy_cap_s: float | None = None, need_idle: bool = True) -> RouterResult:
        """Poll until ready or the deadline. Returns an ``ok`` placeholder result (with wait stats) when ready.

        S14.3: ``offline`` (connect error, RemoteDisconnected, non-200 ``/models``) is transient — the link to the
        model host drops and returns within seconds — so it is re-polled with bounded backoff (``OFFLINE_BACKOFF_S``,
        then ``OFFLINE_BACKOFF_MAX_S``, never above ``poll_interval_s`` or the time left). ``offline`` is returned only
        when the deadline expires while still offline, or when one continuous offline stretch exceeds
        ``offline_grace_s`` (``None`` = up to the deadline; ``0`` = the pre-S14.3 one-shot). ``model_missing`` is
        still returned on the first poll that shows it. R7 ``busy_cap_s`` (a fallback entry only): a busy / leased /
        other-model / loading / idle wait ends as ``busy_timeout`` after this long, so the chain can move on."""
        if self.key_missing:   # R7: a named key the profile .env does not set -> never sent unauthenticated
            return RouterResult("error", error=self.key_problem)
        start = self.clock()
        end = start + max(0.0, float(deadline_s))
        grace = None if offline_grace_s is None else max(0.0, float(offline_grace_s))
        polls = 0
        reason = None
        offline_retries = 0
        offline_since = None
        last_error = None
        busy_since = None
        while True:
            polls += 1
            s = self.status()
            state = s["state"]
            now = self.clock()
            waited = int(round((now - start) * 1000))
            if state == "offline":
                last_error = s.get("error")
                if offline_since is None:
                    offline_since = now
                left = end - now
                if grace is not None:
                    left = min(left, grace - (now - offline_since))
                if left <= 0:
                    return RouterResult("offline", error=last_error, wait_ms=waited, polls=polls, wait_reason=reason,
                                        offline_retries=offline_retries, last_error=last_error)
                step = OFFLINE_BACKOFF_S[offline_retries] if offline_retries < len(OFFLINE_BACKOFF_S) \
                    else OFFLINE_BACKOFF_MAX_S
                offline_retries += 1
                self.sleep(min(step, OFFLINE_BACKOFF_MAX_S, self.cfg["poll_interval_s"], left))
                continue
            offline_since = None
            if state == "refused":   # hermes only: final, nothing was sent
                return RouterResult("error", error=f"refused:{s['error']}", wait_ms=waited, polls=polls,
                                    offline_retries=offline_retries, last_error=last_error)
            if state == "available":   # openai-local only: a free slot can never be proven
                if not need_idle:
                    return RouterResult("ok", wait_ms=waited, polls=polls, wait_reason=reason,
                                        offline_retries=offline_retries, last_error=last_error)
                return RouterResult("busy_timeout", error="idle_unprovable", wait_ms=waited, polls=polls,
                                    wait_reason="idle_unprovable", offline_retries=offline_retries,
                                    last_error=last_error)
            if state == "ready":
                return RouterResult("ok", wait_ms=waited, polls=polls, wait_reason=reason,
                                    offline_retries=offline_retries, last_error=last_error)
            if state == "missing":
                return RouterResult("model_missing", error="model_not_advertised", wait_ms=waited, polls=polls,
                                    offline_retries=offline_retries, last_error=last_error)
            reason = {"busy": "slots_busy"}.get(state, state)
            remaining = end - self.clock()
            if busy_cap_s is not None:
                busy_since = now if busy_since is None else busy_since
                remaining = min(remaining, busy_cap_s - (now - busy_since))
            if remaining <= 0:
                return RouterResult("busy_timeout", error=reason, wait_ms=waited, polls=polls, wait_reason=reason,
                                    offline_retries=offline_retries, last_error=last_error)
            self.sleep(min(self.cfg["poll_interval_s"], remaining))

    def _check_budget(self) -> RouterResult | None:
        cap = self.cfg["budget_usd_month"]
        if cap is None:
            return None
        if self._budget_file is None:
            return RouterResult("budget_exceeded", error="budget_state_error", sampler=self.sampler)
        entry, err = read_spend(self.cfg, now=self.utc_now(), default_file=str(self._budget_file))
        if err is not None:
            return RouterResult("budget_exceeded", error=err, sampler=self.sampler)
        if entry["usd"] >= float(cap):
            return RouterResult("budget_exceeded", error="month_cap", sampler=self.sampler)
        return None

    def _record_spend(self, res: RouterResult) -> None:
        cap = self.cfg["budget_usd_month"]
        if cap is None or self._budget_file is None:
            return
        cost = (
            (int(res.tokens_in) / 1_000_000.0) * float(self.cfg["price_in_per_mtok"])
            + (int(res.tokens_out) / 1_000_000.0) * float(self.cfg["price_out_per_mtok"])
        )
        month = _month_key(self.utc_now())
        path = self._budget_file
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_name(f".{path.name}.lock")
        fd = win_io.open_file(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            win_io.lock(fd, exclusive=True, blocking=True)
            doc = _read_ledger_doc(path)
            cur = _month_entry(doc, month)
            doc[month] = {
                "usd": cur["usd"] + cost,
                "in": cur["in"] + int(res.tokens_in),
                "out": cur["out"] + int(res.tokens_out),
                "calls": cur["calls"] + 1,
            }
            tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                    json.dump(doc, fh, indent=1, sort_keys=True)
                    fh.flush()
                    os.fsync(fh.fileno())
                if win_io.is_link(path):
                    raise ValueError("budget_state_error")
                win_io.replace(tmp_path, path)
            except BaseException:
                try:
                    os.unlink(tmp_path)
                except FileNotFoundError:
                    pass
                raise
            win_io.sync_dir(path.parent, nofollow=False)
        finally:
            try:
                win_io.unlock(fd)
            finally:
                os.close(fd)

    def complete(self, messages: list[dict], schema: dict, schema_name: str = "ruby", deadline_s: float = 0.0, *,
                 offline_grace_s: float | None = None, transport_retries: int = 0, purpose: str | None = None,
                 restricted: bool = True) -> RouterResult:
        """One schema-constrained completion. ``offline_grace_s`` is passed to ``wait_ready``. S14.3:
        ``transport_retries`` (0 or 1) re-sends the request once after a transport error that happened *before any
        response* (RemoteDisconnected, ConnectionReset, refused, connect/first-byte timeout), after ``wait_ready``
        says ready again and only while the deadline has time left. A request the server answered (any status, any
        body, or an error tagged ``ruby_phase = "response"``) is never re-sent. ``purpose`` / ``restricted`` are read
        by the hermes client only (the consent scope, and whether WORK / local-only content is in ``messages``)."""
        try:
            blocked = self._check_budget()
            if blocked is not None:
                return blocked
            if self.hermes is not None:
                return self._complete_hermes(messages, schema, deadline_s, offline_grace_s, purpose, restricted)
            retries = max(0, min(1, int(transport_retries)))
            if self.chain:
                end = self.clock() + max(0.0, float(deadline_s))
                need = estimate_prompt_tokens(messages) + int(self.cfg["max_tokens"])
                res = self._run_chain(end, offline_grace_s, need, lambda ep, left, grace, cap: ep._complete(
                    messages, schema, schema_name, left, grace, retries, cap), request=True)
                self.answered[res.endpoint or "none"] = self.answered.get(res.endpoint or "none", 0) + 1
            else:
                res = self._complete(messages, schema, schema_name, deadline_s, offline_grace_s, retries)
            if res.outcome == "ok":
                self._record_spend(res)
            return res
        except Exception as exc:  # noqa: BLE001 — never raise into the tick
            return RouterResult("error", error=type(exc).__name__, sampler=self.sampler)

    def _run_chain(self, end: float, offline_grace_s, need, call, *, request: bool) -> RouterResult:
        """R7: try the chain in order within one deadline (``end``). ``need`` = estimated prompt + max_tokens (None for
        a readiness wait); ``request`` = a completion (False = a readiness wait).

        - A non-last entry gets ``failover_grace_s`` of offline re-polling (capped by the caller's grace); the last
          usable entry gets the caller's grace as before. A later entry starts only while time is left — except with
          a zero deadline (``scan_recovery``): then every usable entry gets one readiness poll and nothing waits.
        - A fallback entry (not the primary) that is busy / leased / on another model is left for the next entry after
          ``FALLBACK_BUSY_WAIT_S`` unless it is the last one tried; the primary is waited on as before R7.
        - Health memory: a request skips an entry remembered unreachable; a readiness wait re-polls it (a wait is
          meant to wait; the memory only saves a request's grace), except with a zero deadline.
        - A readiness wait with ``offline_grace_s=None`` (the dream's model-stage re-wait: wait up to the deadline for
          a connection) polls the usable entries in turn, each for ``failover_grace_s``, until one is ready or the
          deadline passes (it stops early when no entry is offline / busy, e.g. all ``model_missing``, as the single
          endpoint returns ``model_missing`` at once); with one usable entry it simply waits on it as before R7.
        Waits / polls / retries are summed over the attempts; latency is the final entry's. ``attempts`` lists each
        entry once, in chain order, with its latest outcome."""
        start = self.clock()
        immediate = end <= start
        attempts: dict[str, dict] = {}
        skip: dict[str, str] = {}
        for label, ep in self.chain:
            if ep.key_missing:
                skip[label] = ep.key_problem
            elif need is not None and ep.cfg["context_limit_tokens"] is not None and \
                    need > int(ep.cfg["context_limit_tokens"]):
                skip[label] = "context_limit"
            elif (request or immediate) and self.health.is_down(ep.health_key, start):
                skip[label] = "recently_unreachable"
        usable = [label for label, _ in self.chain if label not in skip]
        cycling = not request and offline_grace_s is None and not immediate and len(usable) > 1
        fg = float(self.cfg["failover_grace_s"])
        ttl = float(self.cfg["health_memory_s"])
        sums = {"wait_ms": 0, "polls": 0, "offline_retries": 0, "transport_retries": 0}
        final, last_error, done = None, None, False
        while True:
            waiting_for = False   # cycling: did an entry end offline / timed out / busy this round (worth waiting for)?
            for label, ep in self.chain:
                if done:
                    break
                if label in skip:
                    attempts[label] = {"endpoint": label, "outcome": "skipped", "error": skip[label]}
                    continue
                left = end - self.clock()
                if label != usable[0] and left <= 0 and not immediate:
                    if label not in attempts or not cycling:
                        attempts[label] = {"endpoint": label, "outcome": "skipped", "error": "deadline"}
                    continue
                last = label == usable[-1] and not cycling
                grace = offline_grace_s if last else (fg if offline_grace_s is None else min(fg, float(offline_grace_s)))
                cap = None if (label == PRIMARY_LABEL or last) else FALLBACK_BUSY_WAIT_S
                res = call(ep, max(0.0, left), grace, cap)
                for k in sums:
                    sums[k] += int(getattr(res, k) or 0)
                last_error = res.last_error or last_error
                attempts[label] = {"endpoint": label, "outcome": res.outcome, "error": res.error}
                final = (label, ep, res)
                if _fails_over(res):
                    unreachable = res.outcome in ("offline", "timeout")
                    waiting_for = waiting_for or unreachable
                    self.health.failed(ep.health_key, self.clock(), ttl, unreachable=unreachable)
                    continue
                if cap is not None and res.outcome == "busy_timeout":
                    waiting_for = True
                    continue   # a busy / other-model fallback: try the next entry (not a failure; nothing remembered)
                if res.outcome in ("ok", "invalid_output"):
                    self.health.mark_up(ep.health_key)
                done = True   # final: later entries are neither tried nor listed
            if done or not cycling or not waiting_for or end - self.clock() <= 0:
                break
            self.sleep(min(OFFLINE_BACKOFF_MAX_S, self.cfg["poll_interval_s"], end - self.clock()))
        listed = [attempts[label] for label, _ in self.chain if label in attempts]
        if final is None:   # every entry skipped (all remembered unreachable / no key / too small)
            res = RouterResult("offline", error="no_usable_endpoint",
                               sampler={**self.sampler, "attempts": [dict(a) for a in listed]})
            res.attempts = listed
            return res
        label, ep, res = final
        for k, v in sums.items():
            setattr(res, k, v)
        res.last_error = res.last_error or last_error
        answered = res.outcome == "ok" or (request and res.outcome == "invalid_output")
        res.endpoint = label if answered else None
        res.attempts = listed
        res.sampler = {**ep.sampler, "attempts": [dict(a) for a in listed]}
        if answered:
            res.sampler["endpoint"] = label
        return res

    def _complete(self, messages, schema, schema_name, deadline_s, offline_grace_s=None, retries=0,
                  busy_cap_s=None) -> RouterResult:
        if self.local:
            return self._complete_local(messages, schema, deadline_s, offline_grace_s, retries)
        end = self.clock() + max(0.0, float(deadline_s))
        res = self.wait_ready(deadline_s, offline_grace_s) if busy_cap_s is None else \
            self._wait_one(deadline_s, offline_grace_s, busy_cap_s)
        res.sampler = self.sampler
        if res.outcome != "ok":
            return res
        c = self.cfg
        body = {
            "model": c["model"], "messages": messages, "stream": False,
            "temperature": c["temperature"], "top_p": c["top_p"], "top_k": c["top_k"], "max_tokens": c["max_tokens"],
        }
        is_openai_api = c["cloud"] or c["openai_api"]
        if not is_openai_api or c["cloud_response_format"] == "json_schema":
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": schema_name, "strict": True, "schema": schema}}
        if not is_openai_api:
            body["chat_template_kwargs"] = {"enable_thinking": c["enable_thinking"]}
        while True:
            t0 = self.clock()
            try:
                code, doc = self._send("POST", c["base_url"] + "/v1/chat/completions", body,
                                       c["connect_timeout_s"], c["total_timeout_s"])
            except OSError as exc:
                timed_out = isinstance(exc, (socket.timeout, TimeoutError))
                res.latency_ms = int(round((self.clock() - t0) * 1000)) if timed_out else None
                res.outcome, res.error = ("timeout", "total_timeout") if timed_out else ("offline", type(exc).__name__)
                res.last_error = res.error
                answered = getattr(exc, "ruby_phase", None) == RESPONSE_PHASE
                if answered:
                    res._after_response = True   # R7: the server answered; a chain never re-asks another entry
                left = end - self.clock()
                if answered or res.transport_retries >= retries or left <= 0:
                    return res
                again = self.wait_ready(left, offline_grace_s) if busy_cap_s is None else \
                    self._wait_one(left, offline_grace_s, busy_cap_s)
                res.wait_ms += again.wait_ms
                res.polls += again.polls
                res.offline_retries += again.offline_retries
                res.last_error = again.last_error or res.last_error
                if again.outcome != "ok":
                    res.outcome, res.error = again.outcome, again.error
                    res.wait_reason = again.wait_reason or res.wait_reason
                    return res
                res.transport_retries += 1
                res.outcome, res.error, res.latency_ms = "ok", None, None
                continue
            break
        res.latency_ms = int(round((self.clock() - t0) * 1000))
        if code != 200 or not isinstance(doc, dict):
            res.outcome, res.error = "http_error", f"http_{code}"
            return res
        usage = doc.get("usage") if isinstance(doc.get("usage"), dict) else {}
        res.tokens_in = int(usage.get("prompt_tokens") or 0)
        res.tokens_out = int(usage.get("completion_tokens") or 0)
        res.model = doc.get("model") if isinstance(doc.get("model"), str) else c["model"]
        try:
            content = doc["choices"][0]["message"]["content"]
            data = parse_content(content)
        except (KeyError, IndexError, TypeError, ValueError):
            res.outcome, res.error = "invalid_output", "unparseable"
            return res
        errs = validate(data, schema)
        if errs:
            res.outcome, res.error = "invalid_output", f"schema:{len(errs)}"
            return res
        res.data = data
        return res

    def _complete_local(self, messages, schema, deadline_s, offline_grace_s=None, retries=0) -> RouterResult:
        """Beta 6 T3 openai-local completion: availability (never an idle claim), one bounded plain chat through the
        loopback transport, the strict ``local_chat`` reply check, then the same client-side JSON-schema validation
        as the llama.cpp client. The S14.3 rule is kept: at most one re-send, only after a transport error before any
        response. There is no fallback: every failure is this endpoint's outcome."""
        from . import local_chat  # local import keeps router importable on its own
        end = self.clock() + max(0.0, float(deadline_s))
        res = self._wait_one(deadline_s, offline_grace_s, need_idle=False)
        res.sampler = self.sampler
        if res.outcome != "ok":
            return res
        c = self.cfg
        try:
            url, body = local_chat.build_request(port=self.port, model=c["model"], messages=messages,
                                                 max_tokens=int(c["max_tokens"]), temperature=c["temperature"],
                                                 top_p=c["top_p"])
        except ValueError:
            res.outcome, res.error = "error", "request_invalid"
            return res
        if url != f"http://{LOCAL_HOST}:{self.port}/v1/chat/completions":   # pragma: no cover — codec invariant
            res.outcome, res.error = "error", "request_invalid"
            return res
        while True:
            t0 = self.clock()
            try:
                code, raw = self._local("POST", body, c["connect_timeout_s"], c["total_timeout_s"])
            except OSError as exc:
                timed_out = isinstance(exc, (socket.timeout, TimeoutError))
                res.latency_ms = int(round((self.clock() - t0) * 1000)) if timed_out else None
                res.outcome, res.error = ("timeout", "total_timeout") if timed_out else ("offline", type(exc).__name__)
                res.last_error = res.error
                answered = getattr(exc, "ruby_phase", None) == RESPONSE_PHASE
                left = end - self.clock()
                if answered or res.transport_retries >= retries or left <= 0:
                    return res
                again = self._wait_one(left, offline_grace_s, need_idle=False)
                res.wait_ms += again.wait_ms
                res.polls += again.polls
                res.offline_retries += again.offline_retries
                res.last_error = again.last_error or res.last_error
                if again.outcome != "ok":
                    res.outcome, res.error = again.outcome, again.error
                    res.wait_reason = again.wait_reason or res.wait_reason
                    return res
                res.transport_retries += 1
                res.outcome, res.error, res.latency_ms = "ok", None, None
                continue
            break
        res.latency_ms = int(round((self.clock() - t0) * 1000))
        if code != 200:   # a 3xx is never followed: it is this endpoint's http_error
            res.outcome, res.error = "http_error", f"http_{code}"
            return res
        try:
            text = local_chat.parse_response(raw)
        except ValueError as exc:   # content-free category, e.g. "local_chat: tool or non-text output"
            res.outcome, res.error = "invalid_output", str(exc)[:64]
            return res
        doc = _strict_json(raw)
        usage = doc.get("usage") if isinstance(doc, dict) and isinstance(doc.get("usage"), dict) else {}
        tin, tout = usage.get("prompt_tokens"), usage.get("completion_tokens")
        res.tokens_in = tin if type(tin) is int and tin >= 0 else 0
        res.tokens_out = tout if type(tout) is int and tout >= 0 else 0
        model = doc.get("model") if isinstance(doc, dict) else None
        res.model = model if isinstance(model, str) and len(model) <= local_chat.MAX_MODEL_CHARS else c["model"]
        try:
            data = parse_content(text)
        except ValueError:
            res.outcome, res.error = "invalid_output", "unparseable"
            return res
        errs = validate(data, schema)
        if errs:
            res.outcome, res.error = "invalid_output", f"schema:{len(errs)}"
            return res
        res.data = data
        return res

    def _complete_hermes(self, messages, schema, deadline_s, offline_grace_s, purpose, restricted) -> RouterResult:
        """Beta 6 model4: one request through the injected Hermes capability (see the module docstring)."""
        from .hermes_model import Refused  # local import keeps router importable on its own
        hm, c = self.hermes, self.cfg

        def refused(code: str, res: RouterResult | None = None) -> RouterResult:
            res = res if res is not None else RouterResult("error", sampler=self.sampler)
            res.outcome, res.error, res.data = "error", f"refused:{code}", None
            return res

        if purpose is None:
            return refused("scope_missing")
        if purpose not in hm.consent.scopes:
            return refused("scope")
        if hm.location == "cloud" and restricted is not False:
            return refused("privacy_excluded")
        if not _hermes_messages_ok(messages):
            return refused("messages_invalid")
        res = self._wait_one(deadline_s, offline_grace_s, need_idle=False)
        res.sampler = self.sampler
        if res.outcome != "ok":
            return res
        limits, key = hm.consent.limits, hm.consent.key
        reserve_tokens = estimate_prompt_tokens(messages) + int(c["max_tokens"])
        reserve_cost = float(limits.reserve_usd_per_request)
        try:
            day = hm.day()
            hm.ledger.charge(key, day, tokens=reserve_tokens, cost=reserve_cost, limits=limits)
        except Refused as exc:
            return refused(str(exc), res)
        except Exception:  # noqa: BLE001 — an unusable ledger never means an unlimited budget
            return refused("ledger_unreadable", res)
        # provider5: every charged request carries its cost attribution in the content-free sampler (and so in the
        # tick row): ``reserved`` until Hermes reports a cost, ``reported`` after, ``local`` for a local route.
        cloud = hm.location == "cloud"
        res.sampler = dict(self.sampler, cost_usd=round(reserve_cost, 9), cost_basis="reserved" if cloud else "local")
        t0 = self.clock()
        try:
            out = hm.call(messages, temperature=c["temperature"], max_tokens=int(c["max_tokens"]),
                          timeout=float(c["total_timeout_s"]), purpose=purpose)
        except PermissionError:   # e.g. Hermes' PluginLlmTrustError: the host did not authorize this route
            return refused("host_denied", res)
        except (TimeoutError, socket.timeout):
            res.outcome, res.error = "timeout", "host_timeout"
            return res
        except Exception as exc:  # noqa: BLE001 — final: the host may have delivered it, so never re-sent
            res.outcome, res.error = "error", f"host:{type(exc).__name__}"
            return res
        res.latency_ms = int(round((self.clock() - t0) * 1000))
        usage = getattr(out, "usage", None)
        tin, tout = getattr(usage, "input_tokens", None), getattr(usage, "output_tokens", None)
        tin = tin if type(tin) is int and tin >= 0 else 0
        tout = tout if type(tout) is int and tout >= 0 else 0
        cost = getattr(usage, "cost_usd", None)
        known_cost = isinstance(cost, (int, float)) and not isinstance(cost, bool) and 0 <= cost < float("inf")
        try:   # true up to what Hermes reported; anything unreported keeps the reservation
            hm.ledger.adjust(key, day, tokens=(tin + tout - reserve_tokens) if tin + tout else 0,
                             cost=(float(cost) - reserve_cost) if known_cost and cloud else 0.0)
            if known_cost and cloud:
                res.sampler = dict(res.sampler, cost_usd=round(float(cost), 9), cost_basis="reported")
            elif known_cost and cost > 0:   # a cost on a "local" route is a misclassification signal: keep it visible
                res.sampler = dict(res.sampler, cost_usd=round(float(cost), 9), cost_basis="local_reported")
        except Exception:  # noqa: BLE001 — the reservation stays charged (conservative)
            pass
        res.tokens_in, res.tokens_out = tin, tout
        if hm.refusal():   # revoked / removed / network switched off while the request ran: never used
            return refused("revoked_during_call", res)
        if getattr(out, "provider", None) != hm.consent.route.binding or getattr(out, "model", None) != c["model"]:
            return refused("attribution_mismatch", res)   # a host-side fallback answered: never used
        res.model = c["model"]
        text = getattr(out, "text", None)
        if not isinstance(text, str):
            res.outcome, res.error = "invalid_output", "no_text"
            return res
        if len(text) > MAX_HERMES_REPLY_CHARS:
            res.outcome, res.error = "invalid_output", "response_too_large"
            return res
        try:
            data = parse_content(text)
        except ValueError:
            res.outcome, res.error = "invalid_output", "unparseable"
            return res
        errs = validate(data, schema)
        if errs:
            res.outcome, res.error = "invalid_output", f"schema:{len(errs)}"
            return res
        res.data = data
        return res
