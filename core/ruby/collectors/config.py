"""Collector config ``collectors.json`` (in the Ruby data dir), schema ``ruby-collectors/v1``.

Generic: no calendar/account/project names, coordinates or paths are defaulted. A source section that is
absent (or ``"enabled": false``) is not collected. Unmapped calendars/projects/lists/accounts fall to the
strictest lane (``work``) unless ``unmapped_lane`` says otherwise. Until R6 that made a missing mapping only *more*
restricted (WORK texts were pointer-only). Since R6 (owner, 2026-12-04, confirmed 2026-12-05) WORK-lane texts may be
worded plainly, content and names included, so an unmapped source's records can appear in texts like any WORK record
(iMessage only); the WORK lane still means: no questions, no proposed actions, no Telegram fallback.
See ``config/collectors.example.json``.
"""
from __future__ import annotations

import copy
import json
import math
from pathlib import Path
import re
from urllib.parse import urlsplit

from .. import planning_firewall as firewall
from .base import IGNORE, LANES, STRICT_LANE

LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 &-]{0,23}$")  # = ruby.validate.LABEL_RE (S13 lane_labels seam)

SCHEMA = "ruby-collectors/v1"
FILE_NAME = "collectors.json"
SOURCES = ("calendar", "travel", "todoist", "reminders", "weather", "bills", "mail", "kanban")
BACKENDS = ("almanac", "conduit")
MAIL_BACKENDS = ("apple", "imap")
KANBAN_STATUSES = frozenset({"triage", "todo", "scheduled", "ready", "running", "blocked", "review", "done", "archived"})
ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

DEFAULT_TIMEOUTS = {"default": 20, "calendar": 35, "travel": 30, "todoist": 20, "reminders": 35, "weather": 20,
                    "bills": 5, "mail": 10, "notes_obsidian": 10, "notes_apple": 30, "kanban": 10}
NOTES_KINDS = {"obsidian": "notes_obsidian", "apple": "notes_apple"}  # ``notes.<kind>`` -> snapshot source

DEFAULTS = {
    "calendar": {"lanes": {}, "accounts": {}, "unmapped_lane": STRICT_LANE, "horizon_h": 24, "limit": 300},
    "travel": {"budget_s": 25, "max_events": 8,
               "osrm": {"enabled": True, "lanes": ["personal", "business"], "home_coords": None, "coord_decimals": 2,
                        "mode": "driving"}},
    "todoist": {"projects": {}, "unmapped_lane": STRICT_LANE, "horizon_h": 48, "env_var": "TODOIST_API_KEY",
                "limit": 100},
    "reminders": {"lists": {}, "unmapped_lane": STRICT_LANE, "horizon_h": 48, "limit": 100},
    "weather": {"lat": None, "lon": None, "hours": 24, "block_h": 3},
    "bills": {"path": None, "horizon_days": 7, "overdue_days": 14, "limit": 50},
    "mail": {"backend": "apple", "accounts": {}, "unmapped_lane": STRICT_LANE, "since_h": 24, "limit": 200,
             "bodies": {"enabled": True, "per_message_chars": 2000, "total_chars": 20000, "max_messages": 50},
             "imap": {"host": "imap.gmail.com", "port": 993, "ssl": True, "user": "",
                      "password_env": "RUBY_MAIL_APP_PASSWORD", "mailbox": "INBOX", "timeout_s": 20,
                      "env_file": None}},
    # Notes (S7). Configured as ``notes: {obsidian: {...}, apple: {...}}``; parsed into flat per-source sections.
    # Ticks read ``since_h`` within the tick timeout (``timeouts_s``); the twice-daily learned-profile scan (S9) reads
    # ``scan_since_h`` (30 days) with its own ``scan_limit`` / ``scan_total_chars`` and a larger ``scan_timeout_s``.
    "notes_obsidian": {"vault": None, "folders": {}, "unmapped_lane": STRICT_LANE, "exclude": [".obsidian/*", ".trash/*"],
                       "since_h": 24, "recent": 10, "limit": 50, "per_note_chars": 1500, "total_chars": 12000,
                       "max_file_bytes": 512000, "scan_since_h": 720, "scan_limit": 200, "scan_total_chars": 120000,
                       "scan_timeout_s": 30},
    "notes_apple": {"folders": {}, "unmapped_lane": STRICT_LANE, "exclude_folders": ["Recently Deleted"],
                    "since_h": 24, "recent": 10, "limit": 50, "per_note_chars": 1500, "total_chars": 12000,
                    "scan_since_h": 720, "scan_limit": 200, "scan_total_chars": 120000, "scan_timeout_s": 150},
    "conduit": {"db": None, "device": None, "calendars": {}, "reminders_lists": {}, "unmapped_lane": STRICT_LANE,
                "horizon_h": 24, "limit": 300},
    "kanban": {"db": None, "board": None, "lane": "personal", "assignees": {}, "projects": {},
               "statuses": ["triage", "todo", "scheduled", "ready", "running", "blocked", "review"],
               "stale_h": 72, "limit": 50, "include_body": False, "body_chars": 1200},
}
NOTES_INTS = ("recent", "limit", "per_note_chars", "total_chars", "max_file_bytes", "scan_limit", "scan_total_chars")
MAPPING_KEYS = {"calendar": ("lanes", "accounts"), "todoist": ("projects",), "reminders": ("lists",),
                "mail": ("accounts",), "notes_obsidian": ("folders",), "notes_apple": ("folders",),
                "conduit": ("calendars", "reminders_lists"), "kanban": ("assignees", "projects")}


class ConfigError(ValueError):
    pass


def _absolute_path(key: str, value) -> str:
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise ConfigError(f"{key} must be an absolute path")
    return value


def _loopback_url(key: str, value, *, trailing_slash: bool = False) -> str:
    message = f"{key} must be an absolute loopback http(s) URL"
    if (not isinstance(value, str) or not value or value != value.strip() or "\\" in value
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ConfigError(message)
    try:
        parts = urlsplit(value)
        host = parts.hostname
        parts.port  # Validate port syntax and range.
    except ValueError as exc:
        raise ConfigError(message) from exc
    if (parts.scheme.lower() not in ("http", "https") or not parts.netloc or host is None
            or host.casefold() not in ("127.0.0.1", "::1", "localhost")
            or parts.username is not None or parts.password is not None or parts.query or parts.fragment):
        raise ConfigError(message)
    if trailing_slash:
        return value.rstrip("/") + "/"
    return value


def _merge(default: dict, given: dict) -> dict:
    out = copy.deepcopy(default)
    for k, v in given.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k not in ("lanes", "accounts", "projects",
                                                                                "lists", "folders", "calendars",
                                                                                "reminders_lists", "assignees"):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _check_connector(source, given, cfg):
    if not {'provider', 'account', 'connector_lane'}.intersection(given):
        return
    window = {'calendar': 'horizon_h', 'mail': 'since_h', 'todoist': 'horizon_h'}
    if source not in window or given.get('provider') != 'hermes':
        raise ConfigError(f'{source}: invalid connector provider')
    allowed = {'provider', 'account', 'connector_lane', 'enabled', window[source]}
    if source != 'todoist':
        allowed.add('limit')
    if any(k not in allowed and not k.startswith('_') for k in given):
        raise ConfigError(f'{source}: incompatible connector options')
    account = given.get('account')
    if not isinstance(account, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,31}', account):
        raise ConfigError(f'{source}: explicit connector account alias required')
    if given.get('connector_lane') not in LANES:
        raise ConfigError(f'{source}: connector_lane must be personal, business or work')
    if type(given.get('enabled', True)) is not bool:
        raise ConfigError(f'{source}: enabled must be true or false')
    for key, maximum in ((window[source], 168), ('limit', 500)):
        if key in given and (type(given[key]) is not int or not 1 <= given[key] <= maximum):
            raise ConfigError(f'{source}: invalid {key}')
    seconds = cfg['timeouts_s'].get(source, cfg['timeouts_s']['default'])
    if isinstance(seconds, bool) or not 1 <= seconds <= 120:
        raise ConfigError(f'{source}: connector timeout outside 1-120 seconds')


def parse(doc) -> dict:
    if not isinstance(doc, dict):
        raise ConfigError("collectors config must be an object")
    if doc.get("schema", SCHEMA) != SCHEMA:
        raise ConfigError(f"schema must be {SCHEMA}")
    backend = doc.get("backend", "almanac")
    if backend not in BACKENDS:
        raise ConfigError(f"backend must be one of {BACKENDS}")
    cfg: dict = {"schema": SCHEMA, "backend": backend}
    timeouts = doc.get("timeouts_s", {})
    if not isinstance(timeouts, dict) or not all(_is_num(v) and v > 0 for v in timeouts.values()):
        raise ConfigError("timeouts_s must map source -> positive seconds")
    cfg["timeouts_s"] = {**DEFAULT_TIMEOUTS, **timeouts}
    alm = doc.get("almanac", {})
    if not isinstance(alm, dict):
        raise ConfigError("almanac must be an object")
    if "command" in alm:
        raise ConfigError("almanac.command is not supported; use almanac.json_dir")
    cfg["almanac"] = {"app": alm.get("app"), "bridge_dir": alm.get("bridge_dir")}
    if "json_dir" in alm:
        cfg["almanac"]["json_dir"] = _absolute_path("almanac.json_dir", alm["json_dir"])
    labels = doc.get("lane_labels", {})
    if not isinstance(labels, dict) or set(labels) - {"work"}:
        raise ConfigError("lane_labels must be an object with only pointer lanes (work)")
    for lane, label in labels.items():
        if not isinstance(label, str) or not LABEL_RE.match(label):
            raise ConfigError(f"lane_labels.{lane} must be 1-24 letters, digits, spaces, '&' or '-'")
    cfg["lane_labels"] = dict(labels)
    sections = {s: doc[s] for s in SOURCES if s in doc}
    if "notes" in doc:
        nd = doc["notes"]
        if not isinstance(nd, dict):
            raise ConfigError("notes must be an object")
        unknown = {k for k in nd if not k.startswith("_")} - set(NOTES_KINDS) - {"enabled"}
        if unknown:
            raise ConfigError(f"notes: unknown kinds {sorted(unknown)} (expected {sorted(NOTES_KINDS)})")
        for kind, source in NOTES_KINDS.items():
            if kind in nd and nd.get("enabled", True) is not False:
                sections[source] = nd[kind]
    if "conduit" in doc:
        cd = doc["conduit"]
        if not isinstance(cd, dict):
            raise ConfigError("conduit must be an object")
        unknown = {k for k in cd if not k.startswith("_")} - set(DEFAULTS["conduit"]) - {"enabled"}
        if unknown:
            raise ConfigError(f"conduit: unknown keys {sorted(unknown)}")
        sections["conduit"] = cd
    for source, given in sections.items():
        if not isinstance(given, dict):
            raise ConfigError(f"{source} must be an object")
        _check_connector(source, given, cfg)
        sec = _merge(DEFAULTS[source], {k: v for k, v in given.items() if not k.startswith("_")})
        if source == "todoist" and "base_url" in given:
            sec["base_url"] = _loopback_url("todoist.base_url", given["base_url"], trailing_slash=True)
        if source == "weather" and "base_url" in given:
            sec["base_url"] = _loopback_url("weather.base_url", given["base_url"])
        if source == "mail":
            for key in ("mail_home", "accounts_db"):
                if key in given:
                    sec[key] = _absolute_path(f"mail.{key}", given[key])
            _check_mail(given, sec)
        for key in MAPPING_KEYS.get(source, ()):
            mapping = sec.get(key)
            if not isinstance(mapping, dict):
                raise ConfigError(f"{source}.{key} must be an object")
            bad = {k: v for k, v in mapping.items() if v not in (*LANES, IGNORE)}
            if bad:
                raise ConfigError(f"{source}.{key}: lanes must be one of {LANES + (IGNORE,)}")
        if "unmapped_lane" in sec and sec["unmapped_lane"] not in (*LANES, IGNORE):
            raise ConfigError(f"{source}.unmapped_lane must be one of {LANES + (IGNORE,)}")
        if source == "travel":
            osrm = sec["osrm"]
            if not isinstance(osrm, dict) or type(osrm.get("enabled")) is not bool:
                raise ConfigError("travel.osrm must be an object with a boolean enabled flag")
            lanes = osrm.get("lanes")
            if not isinstance(lanes, list) or any(lane not in ("personal", "business") for lane in lanes):
                raise ConfigError("travel.osrm.lanes must list only personal or business")
            hc = osrm.get("home_coords")
            if hc is not None and not (isinstance(hc, dict) and _is_num(hc.get("lat")) and _is_num(hc.get("lon"))):
                raise ConfigError("travel.osrm.home_coords must be {lat, lon} or null")
        if source in NOTES_KINDS.values():
            _check_notes(source, sec)
        if source == "weather":
            for k in ("lat", "lon"):
                if sec[k] is not None and not _is_num(sec[k]):
                    raise ConfigError(f"weather.{k} must be a number or null")
        if source == "conduit":
            if sec["db"] is not None and (not isinstance(sec["db"], str) or not sec["db"].strip()):
                raise ConfigError("conduit.db must be a path string or null")
            if sec["device"] is not None and (not isinstance(sec["device"], str) or not sec["device"].strip()):
                raise ConfigError("conduit.device must be a non-empty string or null")
            if not _is_num(sec["horizon_h"]) or sec["horizon_h"] <= 0:
                raise ConfigError("conduit.horizon_h must be a positive number")
            if isinstance(sec["limit"], bool) or not isinstance(sec["limit"], int) or sec["limit"] < 0:
                raise ConfigError("conduit.limit must be a non-negative integer")
        if source == "kanban":
            _check_kanban(given, sec)
        cfg[source] = sec
    if (cfg.get('calendar', {}).get('provider') == 'hermes' and enabled(cfg, 'calendar')
            and (enabled(cfg, 'travel') or 'json_dir' in cfg['almanac'])):
        raise ConfigError('Google Calendar cannot be combined with travel or calendar fixtures')
    if "firewall" in doc:  # planning firewall: stamp each enabled section; strict refusals fail the whole config
        try:
            firewall.apply(cfg, doc["firewall"], list(sections))
        except firewall.FirewallError as exc:
            raise ConfigError(str(exc)) from exc
    return cfg


def _check_kanban(given: dict, sec: dict) -> None:
    allowed = set(DEFAULTS["kanban"]) | {"enabled"}
    unknown = {k for k in given if not k.startswith("_")} - allowed
    if unknown:
        raise ConfigError(f"kanban: unknown keys {sorted(unknown)}")
    for key in ("db", "board"):
        if sec[key] is not None and (not isinstance(sec[key], str) or not sec[key].strip()):
            raise ConfigError(f"kanban.{key} must be a non-empty string or null")
    if sec["lane"] not in (*LANES, IGNORE):
        raise ConfigError(f"kanban.lane must be one of {LANES + (IGNORE,)}")
    statuses = sec["statuses"]
    if not isinstance(statuses, list) or not all(isinstance(s, str) and s in KANBAN_STATUSES for s in statuses):
        raise ConfigError(f"kanban.statuses must be a list of known statuses {sorted(KANBAN_STATUSES)}")
    if not _is_num(sec["stale_h"]) or sec["stale_h"] <= 0:
        raise ConfigError("kanban.stale_h must be a positive number")
    for key in ("limit", "body_chars"):
        if isinstance(sec[key], bool) or not isinstance(sec[key], int) or sec[key] < 0:
            raise ConfigError(f"kanban.{key} must be a non-negative integer")
    if not isinstance(sec["include_body"], bool):
        raise ConfigError("kanban.include_body must be a boolean")


def _check_mail(given: dict, sec: dict) -> None:
    allowed = set(DEFAULTS["mail"]) | {"mail_home", "accounts_db", "enabled", "timeout_s"}
    unknown = {k for k in given if not k.startswith("_")} - allowed
    if unknown:
        raise ConfigError(f"mail: unknown keys {sorted(unknown)}")
    if sec["backend"] not in MAIL_BACKENDS:
        raise ConfigError(f"mail.backend must be one of {MAIL_BACKENDS}")
    if not _is_num(sec["since_h"]) or sec["since_h"] <= 0:
        raise ConfigError("mail.since_h must be a positive number")
    if "imap" in given:
        if not isinstance(given["imap"], dict):
            raise ConfigError("mail.imap must be an object")
        unknown_imap = {k for k in given["imap"] if not k.startswith("_")} - set(DEFAULTS["mail"]["imap"])
        if unknown_imap:
            raise ConfigError(f"mail.imap: unknown keys {sorted(unknown_imap)}")
    if sec["backend"] == "imap" or "imap" in given:
        imap = sec["imap"]
        if not isinstance(imap["host"], str) or not imap["host"].strip():
            raise ConfigError("mail.imap.host must be a non-empty string")
        if (sec["backend"] == "imap" and sec.get("enabled", True) is not False) or "user" in (given.get("imap") or {}):
            if not isinstance(imap["user"], str) or not imap["user"].strip():
                raise ConfigError("mail.imap.user must be a non-empty string")
        if isinstance(imap["port"], bool) or not isinstance(imap["port"], int) or not (1 <= imap["port"] <= 65535):
            raise ConfigError("mail.imap.port must be an integer in 1..65535")
        if not isinstance(imap["ssl"], bool):
            raise ConfigError("mail.imap.ssl must be a boolean")
        if not isinstance(imap["password_env"], str) or not ENV_VAR_RE.match(imap["password_env"]):
            raise ConfigError("mail.imap.password_env must match ^[A-Z][A-Z0-9_]*$")
        if not isinstance(imap["mailbox"], str) or not imap["mailbox"].strip():
            raise ConfigError("mail.imap.mailbox must be a non-empty string")
        if not _is_num(imap["timeout_s"]) or imap["timeout_s"] <= 0:
            raise ConfigError("mail.imap.timeout_s must be positive seconds")
        if imap["env_file"] is not None:
            _absolute_path("mail.imap.env_file", imap["env_file"])


def _check_notes(source: str, sec: dict) -> None:
    for k in ("since_h", "scan_since_h"):
        if not _is_num(sec[k]) or sec[k] <= 0:
            raise ConfigError(f"{source}.{k} must be a positive number")
    for k in NOTES_INTS:
        if k in sec and (isinstance(sec[k], bool) or not isinstance(sec[k], int) or sec[k] < 0):
            raise ConfigError(f"{source}.{k} must be a non-negative integer")
    for k in ("exclude", "exclude_folders"):
        if k in sec and not (isinstance(sec[k], list) and all(isinstance(x, str) for x in sec[k])):
            raise ConfigError(f"{source}.{k} must be a list of strings")
    if source == "notes_obsidian" and sec.get("enabled", True) is not False:
        if not isinstance(sec.get("vault"), str) or not sec["vault"].strip():
            raise ConfigError("notes.obsidian.vault must be the vault root path")
    for k in ("timeout_s", "scan_timeout_s"):
        if k in sec and (not _is_num(sec[k]) or sec[k] <= 0):
            raise ConfigError(f"{source}.{k} must be positive seconds")


def _is_num(v) -> bool:
    try:
        return type(v) in (int, float) and math.isfinite(v)
    except OverflowError:
        return False


def path(data_dir: Path) -> Path:
    return data_dir / FILE_NAME


MAX_SETTINGS = 262144


def decode(raw: bytes) -> dict:
    """Choices and scheduled reads must agree on what constitutes a valid document."""
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ConfigError("duplicate collector setting")
        return obj

    def invalid(_):
        raise ConfigError("non-finite collector setting")

    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise ConfigError("non-finite collector setting")
        return number

    if len(raw) > MAX_SETTINGS:
        raise ConfigError("collector settings too large")
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid,
                         parse_float=finite_float)
    except (ValueError, RecursionError) as exc:
        raise ConfigError("collectors.json unreadable") from exc
    if not isinstance(doc, dict):
        raise ConfigError("collector settings must be an object")
    for name in ("calendar", "reminders", "travel", "todoist"):
        if isinstance(doc.get(name), dict) and type(doc[name].get("enabled", False)) is not bool:
            raise ConfigError("invalid collector flag")
    return doc


def apply_task_holds(data_dir, cfg):
    if cfg is None:
        return None
    out = dict(cfg)
    for name in ("reminders", "todoist"):
        if name not in cfg:
            continue
        try:
            (data_dir / (name + "-disconnected")).lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ConfigError("task hold unreadable") from exc
        out[name] = {**cfg[name], "enabled": False}
    return out


def load(data_dir: Path) -> dict | None:
    """``None`` when no collectors.json exists (S1 behaviour); ConfigError when it is invalid."""
    p = path(data_dir)
    if not p.exists():
        return None
    try:
        with p.open("rb") as fh:
            doc = decode(fh.read(MAX_SETTINGS + 1))
    except OSError as exc:
        raise ConfigError("collectors.json unreadable") from exc
    return apply_task_holds(data_dir, parse(doc))


def enabled(cfg: dict, source: str) -> bool:
    sec = cfg.get(source)
    return isinstance(sec, dict) and sec.get("enabled", True) is not False
