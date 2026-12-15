# Cloud Model Endpoint (Opt-In)

By default, Ruby's model router (`core/ruby/router.py`) only connects to a local `llama.cpp` server on loopback (`127.0.0.1`, `::1`, `localhost`) or an explicitly allow-listed private IP. Public DNS names and public IP addresses are refused.

Setting `"cloud": true` in `router.json` is an **explicit, fail-closed opt-in** that allows Ruby to call an OpenAI-compatible cloud HTTPS endpoint (such as OpenRouter or OpenAI).

> [!WARNING]
> **Privacy warning:** Ruby's extraction and judgment prompts include collected **mail, calendar, and notes** content from your profile. When `"cloud": true` is enabled, this content leaves your machine and is sent to the configured third-party cloud API provider. Only enable cloud mode if you understand and accept your provider's data-handling and retention policies.

## What cloud mode does

When `"cloud": true` is set in `router.json`:

1. **Allows public HTTPS hosts:** `base_url` may be a public DNS name or public IP without listing it in `allowed_hosts`.
2. **Skips local-model lifecycle checks:** `Router.status()` immediately returns `{"state": "ready"}` without polling `GET /models`, `GET /slots`, or checking a local GPU lease.
3. **Omits llama.cpp-specific request fields:** `chat_template_kwargs` is omitted from `POST /v1/chat/completions` request bodies (cloud APIs reject it).
4. **Configurable structured output mode:** `"cloud_response_format"` defaults to `"json_schema"` (sending `response_format: {"type": "json_schema", ...}`). Set `"cloud_response_format": "prompt"` to omit `response_format` entirely for providers or models that do not support `json_schema`; Ruby still parses and validates the returned JSON strictly client-side.
5. **Lane guard (`"cloud_lanes"`):** Defaults to `["personal"]`. In the tick judgment path (`core/ruby/judge_tick.py`), any record whose `lane` is not in `cloud_lanes` (missing `lane` counts as `"work"`), as well as any `work`-lane or `local_only` learned fact, is dropped before `wake.evaluate` and before `prompt.build`. Dropped records are counted under `dropped_by_source["lane_guard"]` and added to `prompt_dropped` in the `ticks` row. When `"cloud"` is `false`, `cloud_lanes` is still validated at config load time but ignored (all lanes pass through unchanged).
   - > [!NOTE]
   - > **Follow-up:** `anticipate.py`, `dream.py`, and `scan_tick.py` do not yet enforce `cloud_lanes` and are left for a follow-up change.
6. **All-cloud fallback chains:** If `fallbacks` are configured, each fallback entry inherits `cloud` and `cloud_response_format` from the primary config (there is no per-entry `cloud` flag, so a cloud chain is always all-cloud). Each fallback entry must still provide its own `api_key_env`.

## Fail-closed validation rules

`parse_config` raises `ConfigError` if any of the following fail:

- **HTTPS required:** `base_url` must use `https://` (`http://` and other schemes are rejected). URLs with embedded credentials (`user:pass@host`) are rejected.
- **API key required:** `api_key_env` must be set (cannot be `null`). The named environment variable is read from the profile `.env` file at runtime; if missing or unusable, requests are never sent unauthenticated.
- **Key name format:**
  - When `cloud` is `false` (default): only `HERMES_PROVIDER_<...>_API_KEY` names are accepted.
  - When `cloud` is `true`: plain `<NAME>_API_KEY` names matching `^[A-Z][A-Z0-9_]{0,100}_API_KEY$` (such as `OPENROUTER_API_KEY` or `OPENAI_API_KEY`) are also accepted. Names not ending in `_API_KEY` are always rejected.
- **No local GPU lease:** `gpu_lease_path` must be `null` (there is no local GPU).
- **Valid `cloud_response_format`:** must be `"json_schema"` or `"prompt"`.
- **Valid `cloud_lanes`:** must be a list of lane names from `{"personal", "business", "work"}` (default `["personal"]`). Validated even when `cloud` is `false`.

## Example `router.json` (OpenRouter)

Place this in `<ruby data dir>/router.json` and set `OPENROUTER_API_KEY=...` in your profile `.env` file:

```json
{
 "schema": "ruby-router/v1",
 "cloud": true,
 "base_url": "https://openrouter.ai/api",
 "model": "anthropic/claude-sonnet-4",
 "api_key_env": "OPENROUTER_API_KEY",
 "cloud_response_format": "json_schema",
 "connect_timeout_s": 5,
 "total_timeout_s": 120,
 "temperature": 0.2,
 "top_p": 0.9,
 "top_k": 20,
 "max_tokens": 1024,
 "enable_thinking": false,
 "gpu_lease_path": null
}
```

## Monthly spend cap

To enforce a hard monthly spending ceiling at the router (the single chokepoint for tick, scan, dream, and bench), set `budget_usd_month` and the token price keys in `router.json`:

- **`budget_usd_month`**: Positive number (USD) or `null` (default `null` = no cap, no ledger written).
- **`price_in_per_mtok`**: USD per **million prompt tokens** (default `0.0`, must be `>= 0`).
- **`price_out_per_mtok`**: USD per **million completion tokens** (default `0.0`, must be `>= 0`).
- **`budget_state_file`**: Path to the spend ledger JSON, or `null` (default `null` = `<data dir>/router_spend.json`).

### Behaviour

- **UTC month boundary:** Spend is tracked in `budget_state_file` keyed by UTC month (`YYYY-MM`, e.g. `"2026-12"`). When the UTC month rolls over, spend starts at `$0.0000` for the new month.
- **Cost accounting:** Only successful completions (`outcome == "ok"`) add `in / 1e6 * price_in_per_mtok + out / 1e6 * price_out_per_mtok` to the current month's total and increment `calls`. Failed calls (`offline`, `timeout`, `http_error`, `invalid_output`, etc.) add no cost.
- **Fail-closed enforcement:** Checked in `Router.complete()` **before any network call** (before `wait_ready`):
  - If the current UTC month's spend is `>= budget_usd_month`, `Router.complete()` immediately returns `RouterResult("budget_exceeded", error="month_cap")` without touching the network or ledger.
  - If `budget_state_file` exists (or is a symlink) and cannot be read or parsed, `Router.complete()` immediately returns `RouterResult("budget_exceeded", error="budget_state_error")` — it never spends money blind.
  - A missing ledger file means `$0.0000` spent this month.
- **Worked example (`deepseek/deepseek-v4.1-flash-1214` at `$0.10` / `$0.40` per Mtok, `$2.00` cap):**

```json
{
 "schema": "ruby-router/v1",
 "cloud": true,
 "base_url": "https://openrouter.ai/api",
 "model": "deepseek/deepseek-v4.1-flash-1214",
 "api_key_env": "OPENROUTER_API_KEY",
 "cloud_response_format": "json_schema",
 "budget_usd_month": 2.00,
 "price_in_per_mtok": 0.10,
 "price_out_per_mtok": 0.40,
 "budget_state_file": null
}
```

Inspect current spend anytime (read-only) with `rubyctl.py status`, which prints:
`budget: $0.0012 / $2.00 this month (UTC); 3 calls`

## Local OpenAI-compatible endpoint (e.g. a Hermes API server)

When routing Ruby to a local OpenAI-compatible server (such as the Hermes API server at `http://127.0.0.1:8642/p/ruby`) instead of `llama.cpp`, keep `"cloud": false` and set two explicit keys:

- **`"openai_api": true`** — treats the endpoint as a plain OpenAI-compatible API even when `cloud` is `false`: omits llama.cpp-only request fields (`chat_template_kwargs`) and honours `"cloud_response_format"` (`"json_schema"` or `"prompt"`). Defaults to `false`.
- **`"lane_guard": "on"`** — enforces `"cloud_lanes"` regardless of whether `"cloud"` is `true` or `false`. Valid values are `"auto"` (default: enforce iff `cloud` is `true`), `"on"` (always enforce), and `"off"` (never enforce).

> [!WARNING]
> **`"lane_guard": "on"` is required** when a loopback endpoint fronts a third-party or subscription model: a loopback endpoint still sends your data to whatever serves it, so content policy must not be silently disabled just because the host is `127.0.0.1`.

Example `router.json`:

```json
{
 "schema": "ruby-router/v1",
 "cloud": false,
 "openai_api": true,
 "lane_guard": "on",
 "cloud_lanes": ["personal"],
 "base_url": "http://127.0.0.1:8642/p/ruby",
 "model": "ruby",
 "models_path": "/v1/models",
 "cloud_response_format": "json_schema",
 "connect_timeout_s": 5,
 "total_timeout_s": 120,
 "temperature": 0.2,
 "top_p": 0.9,
 "top_k": 20,
 "max_tokens": 1024,
 "enable_thinking": false,
 "gpu_lease_path": null
}
```

## Reverting to a local endpoint

To switch back to a local `llama.cpp` server:

1. Set `"cloud": false` (or remove the `"cloud"` and `"cloud_response_format"` keys).
2. Set `"base_url"` back to your loopback or allow-listed private address (for example `"http://127.0.0.1:18080"`).
3. Set `"model"` to the local model id advertised by `GET /models`.
4. Set `"api_key_env": null` (or to a `HERMES_PROVIDER_<...>_API_KEY` name if your local relay requires auth).
5. Restore `"gpu_lease_path"` if you use a local GPU lease file.
