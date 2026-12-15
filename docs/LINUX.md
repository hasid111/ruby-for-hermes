# Linux and Hermes Docker container setup

Ruby for Hermes runs on Linux (tested on Debian 13 inside the Hermes Docker container).

## Prerequisites

- **Hermes root home** (for example `/opt/data` in the container, where profiles live at `/opt/data/profiles/<name>/`, or `~/.hermes` on a standard host install).
  - `rubyctl.py` resolves the Linux root home in order: `$HERMES_ROOT_HOME` if set; else `$HERMES_HOME` when `<it>/profiles` exists; else `~/.hermes`.
- **Hermes venv Python** (so `rubyctl.py` can import Hermes' `cron.jobs` store API):

  ```bash
  export HERMES_PY=/opt/hermes/.venv/bin/python
  export HERMES_ROOT=/opt/data
  ```

- **Agent checkout fallback**: if `<root>/hermes-agent` does not exist (as in the container layout where the checkout is `/opt/hermes` and the venv is `/opt/hermes/.venv`), `rubyctl.py` checks `$HERMES_AGENT_DIR` and then falls back to the running interpreter's `sys.prefix` parent or `cron` package location.
- **YAML availability**: `rubyctl.py` and Ruby's YAML readers try PyYAML (`import yaml`) first and fall back to `ruamel.yaml` (`YAML(typ="safe")`) when PyYAML is absent from the venv. Verify one of them is importable:

  ```bash
  "$HERMES_PY" -c "import sqlite3, zoneinfo; zoneinfo.ZoneInfo('America/New_York')"
  "$HERMES_PY" -c "import yaml" 2>/dev/null || "$HERMES_PY" -c "from ruamel.yaml import YAML; print('ruamel.yaml ok')"
  ```

  If PyYAML is installed in a user site-packages directory outside the venv (for example `/opt/data/home/.local/lib/python3.14/site-packages`), you can also pass `PYTHONPATH` when running tools that need it (such as `pytest`).

## Install and verify

Create a `ruby` profile if one does not exist yet, then dry-run and install:

```bash
git clone <repo-url> ruby-for-hermes
cd ruby-for-hermes

hermes profile create ruby   # if not already created
"$HERMES_PY" core/rubyctl.py install --dry-run --hermes-home "$HERMES_ROOT"
"$HERMES_PY" core/rubyctl.py install --hermes-home "$HERMES_ROOT"
```

> **Note on plugin enablement:** On the first run in a container, `hermes plugins enable ruby_feedback` may hit the initial 120s timeout due to uid-drop shim cold start. `rubyctl.py` catches `subprocess.TimeoutExpired` and automatically retries once with a 300s timeout.

Check status and verify the install (expects shadow mode and 3 paused cron jobs):

```bash
"$HERMES_PY" core/rubyctl.py status --hermes-home "$HERMES_ROOT"
"$HERMES_PY" core/rubyctl.py verify --hermes-home "$HERMES_ROOT"
```

## Manual tick, hold/unhold, and uninstall

Run one manual tick in shadow mode, then test `hold` / `unhold`:

```bash
HERMES_HOME="$HERMES_ROOT/profiles/ruby" "$HERMES_PY" "$HERMES_ROOT/profiles/ruby/scripts/ruby_tick.py"

"$HERMES_PY" core/rubyctl.py hold --hermes-home "$HERMES_ROOT"
"$HERMES_PY" core/rubyctl.py unhold --hermes-home "$HERMES_ROOT"
```

To remove Ruby from the profile (disables the plugin, removes Ruby's cron jobs and manifest-tracked files, and archives state):

```bash
"$HERMES_PY" core/rubyctl.py uninstall --hermes-home "$HERMES_ROOT"
```

## Running the offline test suite

```bash
cd core
RUBY_NO_NETWORK=1 PYTHONPATH=/opt/data/home/.local/lib/python3.14/site-packages \
  "$HERMES_PY" -m pytest -q
```

## What does not work on Linux

- **Apple-only collectors & channels**:
  - **iMessage (`imsgcore`)**: the real `imsg` tool is macOS-only. Ruby spawns whatever `imsg_bin` the binding names, so reconciliation is unaffected by the host OS — it is a no-op when no iMessage binding exists. Use Telegram for delivery.
  - **Apple Notes (`notes_apple`)**: relies on JXA (`osascript -l JavaScript`). On non-`darwin` it collects nothing and reports coverage error `unsupported_platform`. Use Obsidian (`notes_obsidian`) instead.
  - **Calendar / Reminders helper app (`almanac`)**: the native `Almanac.app` bridge uses `/usr/bin/open` on macOS. On non-`darwin` (unless `almanac.json_dir` is configured for local JSON fixtures) it collects nothing and reports `unsupported_platform`.
- **Fixed clock**: Ruby's schedule clock is fixed to `America/New_York` (`zoneinfo`).
- **Loopback-only model router**: the local model router only accepts loopback URLs (`127.0.0.1`, `::1`, `localhost`).

Telegram delivery, Obsidian notes (`notes_obsidian`), mail, and the local model router remain fully functional on Linux.
## Read-only store limits

The Ideas engine refuses to preview a routine while the Ruby store has an active WAL or SHM file on Linux.
Its separate content check requires a macOS-only confined reader for that case. Retry when the store is idle;
never delete database sidecars. The Controls dashboard can still show committed records via its private snapshot.

## Optional Missions

See the [offline preparation walkthrough](MISSIONS.md#before-you-start). Use the same `HERMES_PY` as below.
Ruby Controls requires a checkout you own, not writable by other users or groups. On hosts using umask `002`,
create a **new private clone** inside an owner-controlled directory with `umask 077` before cloning. Do not
recursively change an existing shared checkout. Keep the profile and the checkout on separate physical paths.
## Calendar and reminders from your phone (Conduit)

On Linux, Ruby can read your synced iPhone calendar and reminders from the Conduit plugin's SQLite store instead of the macOS `Almanac.app` bridge.

- **Read-only**: Ruby opens the SQLite database in read-only URI mode (`?mode=ro`) and never writes to or creates the file.
- **Prerequisite**: the Conduit plugin must have synced the phone to `$HERMES_HOME/conduit-phone.sqlite3` (or the path configured in `conduit.db`).
- **Device selection & deduplication**: When multiple devices exist in the Conduit store, Ruby automatically selects the freshest device (highest `devices.last_seen`) and deduplicates records by `ref` so events and reminders are never double-counted. Set `conduit.device` to a specific device id string to override automatic selection (omit or set to `null` for automatic selection).

Enable it in `collectors.json` by setting `"backend": "conduit"` and adding the `conduit` section (keep `"calendar"` and `"reminders"` enabled so snapshot scheduling, timeouts, and travel/dayplan behave normally):

```json
{
  "schema": "ruby-collectors/v1",
  "backend": "conduit",
  "conduit": {
    "db": "/opt/data/conduit-phone.sqlite3",
    "device": null,
    "calendars": {
      "Personal": "personal",
      "Work": "work",
      "Holidays": "ignore"
    },
    "reminders_lists": {
      "Personal": "personal"
    },
    "unmapped_lane": "work",
    "horizon_h": 24,
    "limit": 300
  },
  "calendar": {},
  "reminders": {}
}
```

Omit `"db"` (or set it to `null`) to default to `$HERMES_HOME/conduit-phone.sqlite3`.

## Email (IMAP)

On Linux, Ruby can read mail over IMAP instead of macOS Apple Mail's local `Envelope Index`.

- **Strictly read-only**: Ruby opens the mailbox with `SELECT ... (READONLY)` and fetches messages with `BODY.PEEK[]`, so it **never marks mail read** and never modifies, moves, or deletes messages.
- **Gmail prerequisite**: Gmail requires **2-Step Verification (2FA)** and an **App Password** (create one at `myaccount.google.com/apppasswords`).
- **Credentials**: put the App Password in `$HERMES_HOME/.env` under `RUBY_MAIL_APP_PASSWORD` (the cron runner sets `HERMES_HOME` to the profile home; you can also set `imap.env_file` to point to a specific `.env` file). Never put the password in `collectors.json`.
- **Lanes**: map your email address in `mail.accounts` (for example `"zacha112233@gmail.com": "personal"`). Unmapped accounts fall back to `unmapped_lane` (`"work"` by default).

Example `collectors.json` `mail` section:

```json
{
  "mail": {
    "backend": "imap",
    "accounts": {
      "zacha112233@gmail.com": "personal"
    },
    "unmapped_lane": "work",
    "since_h": 24,
    "limit": 200,
    "imap": {
      "host": "imap.gmail.com",
      "port": 993,
      "ssl": true,
      "user": "zacha112233@gmail.com",
      "password_env": "RUBY_MAIL_APP_PASSWORD",
      "mailbox": "INBOX",
      "timeout_s": 20,
      "env_file": null
    }
  }
}
```

## Project board (Kanban)

Ruby can read the Hermes Kanban board (SQLite) as an independent, read-only collector so it knows what tasks are active, running, blocked, or stale.

- **Read-only**: Ruby opens the SQLite database in read-only URI mode (`?mode=ro`) with `PRAGMA query_only = ON` and never writes to or creates the file.
- **Board resolution**: explicit `kanban.db` wins, then `kanban.board` (slug under `<root>/kanban/boards/<slug>/kanban.db`), then `$HERMES_KANBAN_DB`, `$HERMES_KANBAN_BOARD`, `<root>/kanban/current` symlink, and finally `<root>/kanban.db` (where `<root>` is `$HERMES_HOME` or `~/.hermes`).
- **Lanes**: `kanban.assignees` maps an assignee name to a lane first, then `kanban.projects` maps `project_id` to a lane, and unmapped tasks fall back to `kanban.lane` (`"personal"` by default). Mapping an assignee or project to `"ignore"` drops those tasks.
- **Bodies**: task `body` is omitted by default (`"include_body": false`) and clipped to `body_chars` (default `1200`) when enabled.

Example `collectors.json` `kanban` section:

```json
{
  "kanban": {
    "enabled": true,
    "db": null,
    "board": null,
    "lane": "personal",
    "assignees": {
      "ruby": "personal",
      "work-agent": "work"
    },
    "projects": {},
    "statuses": ["triage", "todo", "scheduled", "ready", "running", "blocked", "review"],
    "stale_h": 72,
    "limit": 50,
    "include_body": false,
    "body_chars": 1200
  }
}
```
