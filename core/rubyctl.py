#!/usr/bin/env python3
"""Install / upgrade / status / hold / unhold / uninstall / verify for Ruby in a Hermes home.

Run with Hermes' own Python so the supported cron store API (file-locked, same as the CLI) is used:
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py install   [--hermes-home ~/.hermes] [--dry-run]
                 [--shadow | --live] [--activate]
                 (a fresh install is practice (shadow) mode with every Ruby job PAUSED; --activate creates the
                  jobs active; --live is the explicit live opt-in: pilot at the week-1 ramp, implies --activate;
                  an existing workspace config.json is always kept)
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py upgrade   [--hermes-home ~/.hermes] [--dry-run] [--force]
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py reschedule [--hermes-home ~/.hermes] [--dry-run]   # v4: jobs -> jobs.json grid + tz
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py status|verify [--hermes-home ~/.hermes]
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py hold|unhold   [--hermes-home ~/.hermes]
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py uninstall [--hermes-home ~/.hermes] [--dry-run]
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py facts list|show <id>|forget <id> [--json] [--data-dir DIR]
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py bench [--set FILE] [--runs N] [--baseline-only] [--json] [--data-dir DIR]
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py mode [pilot|shadow] [--by NAME] [--data-dir DIR]
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py digest [--data-dir DIR]        (on-demand shadow digest; sends)
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py bench-export [--data-dir DIR]  (shadow labels -> bench JSONL)
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py intake list|status [--json] [--data-dir DIR]
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py dream status [--json] | run --dry-run   [--data-dir DIR]
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py level [--json] | level set <type> <practice|ask|act> [--by NAME] [--override]
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py hands install|upgrade|status|verify|uninstall [--dry-run] [--json] [--force]
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py hands undo <undo_token>   (S10: queue an undo for hands)
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py patterns list [--all] [--json] | export <file> [--all] | import <file>
                 | retire <id> | learn-gym <outcomes.jsonl>   (S13 learned need-patterns) [--data-dir DIR]
                 | reaudit [--apply] [--json]   (S13.1: remove false recurring-completion misses; dry run by default)
  ~/.hermes/hermes-agent/venv/bin/python rubyctl.py goals list|show|create|update|progress|note|milestone-add|milestone-done
                 |complete|delete [options as ruby_goals.py] | import [--apply]   (Goals Slice 1; P0 import dry run by
                 default) [--json] [--data-dir DIR]

Native Windows: the same commands with Hermes' Windows layout (default home %LOCALAPPDATA%\\hermes, venv\\Scripts):
  & "$env:LOCALAPPDATA\\hermes\\hermes-agent\\venv\\Scripts\\python.exe" core\\rubyctl.py status
  (``--hermes-home`` defaults to %LOCALAPPDATA%\\hermes; printed ``hermes`` follow-up lines use a ``cmd /c "set
   HERMES_HOME=…&& hermes …"`` form that scopes the profile home to that one command in cmd.exe or PowerShell)

Everything lives in the profile ``<HERMES_HOME>/profiles/ruby`` (the profile must already exist;
creating it is a separate gate): scripts in ``scripts/`` (``ruby_tick.py``, ``ruby_digest.py``, ``ruby_dream.py`` + the ``ruby/``
package), the three jobs (tick, shadow digest, S12 dream) in the profile's own cron store, state in ``workspace/``, and (S5) the ``ruby_feedback`` plugin in the
profile's own ``plugins/`` dir, enabled for that profile only through the supported CLI
(``HERMES_HOME=<profile> hermes plugins enable ruby_feedback``; ``RUBY_HERMES_BIN`` overrides the binary). The root
cron store and the root plugins dir are never touched. Uninstall disables the plugin through the same CLI *before*
removing its files (the CLI resolves the plugin from its directory) and verifies it is off ``plugins.enabled``;
"enabled" follows Hermes' load rule: on ``plugins.enabled`` and not on ``plugins.disabled``.

Rollback levels:
  1. hold      -> creates workspace/HOLD; the tick records ``held`` and changes nothing else.
  2. uninstall -> removes exactly the jobs/files in the manifest; archives Ruby's state files to
                  ``profiles/ruby/ruby-archive/removed-<ts>/`` (other workspace files untouched).
  3. manual    -> pre-install cron snapshot path is in the manifest (last resort).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))
from ruby.paths import LEGACY_STATE_NAMES, STATE_NAMES  # noqa: E402  (single source of Ruby's state names)

PROFILE = "ruby"
PLUGIN = "ruby_feedback"
JOB_FIELDS = ("name", "script", "deliver", "enabled_toolsets", "no_agent", "timezone")
LEGACY_TICK = "*/30 8-22 * * *"   # pre-v4 tick grid: still valid (narrower) until `rubyctl reschedule` widens it
# S10: the executor, its Todoist write adapter and its action log ship only to the ruby-hands profile
# (``rubyctl hands install``); Ruby's own install carries just the text-free protocol and the queue writer.
HANDS_ONLY = frozenset({"ruby/hands/executor.py", "ruby/hands/todoist.py", "ruby/hands/log.py"})


# ---------------------------------------------------------------- platform (native Windows port)
# Hermes' own layout, mirrored from hermes_constants / scripts/install.ps1: on Windows the default Hermes home is
# %LOCALAPPDATA%\hermes (not ~/.hermes), the checkout is <home>\hermes-agent and the venv keeps its executables in
# venv\Scripts\*.exe (not venv/bin). Profiles, the per-profile cron store and the plugin layout are the same.


def _windows() -> bool:
    return os.name == "nt"


def default_hermes_home() -> Path:
    """The platform default Hermes home (root, not a profile). On macOS ``HERMES_HOME`` is deliberately not read:
    rubyctl takes the *root* home (``--hermes-home``) and a process HERMES_HOME commonly names a profile. On Linux,
    ``$HERMES_ROOT_HOME`` wins, else ``$HERMES_HOME`` when ``<it>/profiles`` exists (a root home, not a profile)."""
    if _windows():
        local = os.environ.get("LOCALAPPDATA", "").strip()
        return (Path(local) if local else Path.home() / "AppData" / "Local") / "hermes"
    if not _windows() and sys.platform.startswith("linux"):
        root = os.environ.get("HERMES_ROOT_HOME", "").strip()
        if root:
            return Path(root).expanduser()
        hh = os.environ.get("HERMES_HOME", "").strip()
        if hh and (Path(hh).expanduser() / "profiles").is_dir():
            return Path(hh).expanduser()
    return Path.home() / ".hermes"


def agent_dir() -> Path:
    """The Hermes checkout whose cron store API rubyctl uses (``HERMES_AGENT_DIR`` overrides)."""
    env = os.environ.get("HERMES_AGENT_DIR", "").strip()
    if env:
        return Path(env)
    cand = default_hermes_home() / "hermes-agent"
    if cand.is_dir():
        return cand
    if not _windows() and sys.platform.startswith("linux"):
        parent = Path(sys.prefix).parent
        if (parent / "cron").is_dir():
            return parent
        try:
            import cron
            cron_parent = Path(cron.__file__).resolve().parent.parent
            if (cron_parent / "cron").is_dir():
                return cron_parent
        except ImportError:
            pass
    return cand


def venv_exe(agent: Path, name: str) -> Path:
    """``venv/bin/<name>`` (POSIX) or ``venv\\Scripts\\<name>.exe`` (Windows)."""
    return agent / "venv" / "Scripts" / f"{name}.exe" if _windows() else agent / "venv" / "bin" / name


def with_profile_home(profile: Path, command: str) -> str:
    """A copy-pasteable line that runs one ``hermes`` command for the ruby profile only. POSIX:
    ``HERMES_HOME=<profile> hermes …``. Windows has no ``VAR=value cmd`` form; ``cmd /c "set …&& …"`` scopes the
    variable to one child shell and pastes unchanged into cmd.exe or PowerShell (no ``$`` for PowerShell to expand),
    so the profile home never leaks into the rest of the operator's session."""
    if _windows():
        return f'cmd /c "set HERMES_HOME={profile}&& {command}"'
    return f"HERMES_HOME={profile} {command}"


def _safe_console() -> None:
    """A status line must never crash on the console encoding: Windows pipes (SSH, redirection) default to the ANSI
    code page, which cannot encode the ``·`` / ``👎`` in the rhythm lines. Unencodable characters are escaped
    instead; the encoding itself (and therefore any consumer's decoding) is unchanged."""
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", None) or "").lower().replace("-", "").replace("_", "")
        if enc not in ("utf8", "utf8sig") and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="backslashreplace")
            except (ValueError, OSError):
                pass


def _unlink(p: Path) -> None:
    """Remove one manifest-listed file. Windows refuses to delete a file with the read-only attribute (copy2 carries
    it over from a read-only checkout); clear it on that file only and retry once."""
    try:
        p.unlink()
    except PermissionError:
        if not _windows():
            raise
        os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
        p.unlink()


_WIN_DELETE = 0x00010000
_WIN_SHARE_ALL = 0x7          # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
_WIN_OPEN_EXISTING = 3
_WIN_BACKUP_SEMANTICS = 0x02000000   # required to open a directory handle
_WIN_SHARING_VIOLATION = 32


def _win_open_for_delete(path: Path) -> bool:
    """True when *path* could be renamed / deleted now: a DELETE-access open with full sharing fails with a sharing
    violation exactly when another handle (a running tick's SQLite connection, an editor) was opened without
    FILE_SHARE_DELETE. The probe changes nothing and the handle is closed at once."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                wintypes.DWORD, wintypes.HANDLE]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k32.CreateFileW(str(path), _WIN_DELETE, _WIN_SHARE_ALL, None, _WIN_OPEN_EXISTING, _WIN_BACKUP_SEMANTICS, None)
    if h is None or h == wintypes.HANDLE(-1).value:
        return ctypes.get_last_error() != _WIN_SHARING_VIOLATION   # missing / denied: not "in use" (move reports it)
    k32.CloseHandle(h)
    return True


def _is_link(p: Path) -> bool:
    """A symlink, or (Windows) a junction / mount point: never followed by the in-use probe."""
    return p.is_symlink() or bool(getattr(p, "is_junction", lambda: False)())


def busy_state_files(state: list[Path], probe=None) -> list[str]:
    """Windows only: Ruby state paths another process holds open. POSIX can move an open file; Windows cannot, and a
    half-moved archive would strand state after the jobs are already gone, so uninstall checks first. ``[]`` on POSIX
    (or when nothing is held). Links and junctions are skipped, never followed."""
    if probe is None:
        if not _windows():
            return []
        probe = _win_open_for_delete
    busy: list[str] = []

    def walk(p: Path) -> None:
        if _is_link(p) or not (p.is_file() or p.is_dir()):
            return
        if not probe(p):
            busy.append(str(p))
        if p.is_dir():
            for child in sorted(p.iterdir()):
                walk(child)

    for root in state:
        walk(root)
    return busy


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def stamp() -> str:
    return datetime.now().strftime("%Y%m%dT%H%M%S")


def sources() -> dict[str, Path]:
    """Installed relative path (under the profile scripts dir) -> repo source. The whole package ships."""
    out = {"ruby_tick.py": REPO / "ruby_tick.py", "ruby_digest.py": REPO / "ruby_digest.py",
           "ruby_dream.py": REPO / "ruby_dream.py",
           "ruby_controls.py": REPO / "ruby_controls.py",  # Controls v0.1: the plugin's JSON entry
           "ruby_handling.py": REPO / "ruby_handling.py",  # tick focus: handling markers (Ruby's chat agent)
           "ruby_goals.py": REPO / "ruby_goals.py",  # Goals Slice 1: the chat agent's goal entry
           "ruby_controls_goals.py": REPO / "ruby_controls_goals.py",  # Controls v5: Goals/Ideas/Steering bridge
           "ruby_ideas_run.py": REPO / "ruby_ideas_run.py",  # Ideas engine v1: fixed no-agent routine runner
           "ruby_anticipate.py": REPO / "ruby_anticipate.py"}  # P1: anticipation pass (dream external stage, log only)
    for src in sorted((REPO / "ruby").rglob("*.py")):  # subpackages too (ruby/collectors/ since S2)
        if "__pycache__" not in src.parts and src.relative_to(REPO).as_posix() not in HANDS_ONLY:
            out[src.relative_to(REPO).as_posix()] = src
    for src in sorted((REPO / "ruby" / "packs").glob("*.json")):  # S13: shipped pattern packs (none in the repo)
        out[src.relative_to(REPO).as_posix()] = src
    for src in sorted((REPO / "ruby" / "schema").glob("*.json")):  # Controls v4: machine-readable settings schema
        out[src.relative_to(REPO).as_posix()] = src
    return out


def plugin_sources() -> dict[str, Path]:
    """Installed relative path (under the profile plugins dir) -> repo source."""
    root = REPO / "plugins" / PLUGIN
    return {f"{PLUGIN}/{p.name}": p for p in sorted(root.iterdir()) if p.is_file() and p.suffix in (".py", ".yaml")}


def spec() -> dict:
    return json.loads((REPO / "jobs" / "jobs.json").read_text(encoding="utf-8"))


def paths(home: Path) -> dict:
    profile = home / "profiles" / PROFILE
    data = profile / "workspace"
    return {"profile": profile, "data": data, "manifest": data / "manifest.json", "hold": data / "HOLD",
            "scripts": profile / "scripts", "package": profile / "scripts" / "ruby",
            "jobs_json": profile / "cron" / "jobs.json", "backups": profile / "cron" / "backups",
            "archive": profile / "ruby-archive", "plugins": profile / "plugins", "plugin_dir": profile / "plugins" / PLUGIN,
            "config_yaml": profile / "config.yaml", "root_plugin": home / "plugins" / PLUGIN}


def targets(P: dict) -> dict[str, Path]:
    """Every installed file (absolute path string) -> repo source: scripts + plugin."""
    out = {str(P["scripts"] / rel): src for rel, src in sources().items()}
    out.update({str(P["plugins"] / rel): src for rel, src in plugin_sources().items()})
    return out


def _base(P: dict, path: Path) -> str:
    return "plugins" if P["plugins"] in path.parents else "scripts"


def hermes_bin() -> str:
    env = os.environ.get("RUBY_HERMES_BIN")
    if env:
        return env
    cand = venv_exe(agent_dir(), "hermes")   # venv\Scripts\hermes.exe on Windows
    return str(cand) if cand.exists() else (shutil.which("hermes") or "hermes")


def plugin_cli(profile: Path, verb: str) -> tuple[bool, str]:
    """Supported route: ``hermes plugins enable|disable ruby_feedback`` with HERMES_HOME = the ruby profile."""
    env = {**os.environ, "HERMES_HOME": str(profile)}
    cmd = [hermes_bin(), "plugins", verb, PLUGIN]
    for timeout in (120, 300):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=timeout)
            return r.returncode == 0, (r.stdout + r.stderr).strip()[-300:]
        except subprocess.TimeoutExpired:
            continue
        except OSError as exc:
            return False, type(exc).__name__
    return False, "TimeoutExpired"


def plugin_lists(P: dict) -> tuple[list, list]:
    """``(plugins.enabled, plugins.disabled)`` from the profile config (read-only; writes go through the CLI)."""
    path = P["config_yaml"]
    if not path.exists():
        return [], []
    from ruby.yamlcompat import safe_load
    doc = safe_load(path.read_text(encoding="utf-8")) or {}
    plugins = (doc.get("plugins") or {}) if isinstance(doc, dict) else {}
    if not isinstance(plugins, dict):
        return [], []
    lists = [plugins.get(k) for k in ("enabled", "disabled")]
    return tuple(list(v) if isinstance(v, list) else [] for v in lists)  # type: ignore[return-value]


def plugin_enabled(P: dict) -> bool:
    """Hermes' load rule: on the ``plugins.enabled`` allow-list and not on the ``plugins.disabled`` deny-list
    (an explicit disable wins)."""
    enabled, disabled = plugin_lists(P)
    return PLUGIN in enabled and PLUGIN not in disabled


def plugin_listed_enabled(P: dict) -> bool:
    """Still on the allow-list at all (even if the deny-list also names it): uninstall clears this."""
    return PLUGIN in plugin_lists(P)[0]


def disable_plugin(P: dict) -> tuple[bool, str]:
    """Take ``ruby_feedback`` off the profile's allow-list through the supported CLI, idempotently.

    The real ``hermes plugins disable`` must resolve the plugin from its directory, so this runs while the
    files exist. When the directory is already gone (deleted by hand, or left by an older rubyctl) but the
    config still lists the plugin, the repo copy is restored first so the CLI can resolve it; the caller
    removes it again. Returns ``(ok, detail)``; ``ok`` means the allow-list no longer names the plugin.
    """
    if not plugin_listed_enabled(P):
        return True, "already not enabled"
    restored = []
    for rel, src in plugin_sources().items():  # restore only what is missing, so the CLI can resolve it
        dst = P["plugins"] / rel
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            restored.append(dst)
    ok, out = plugin_cli(P["profile"], "disable")
    if restored:
        for dst in restored:
            dst.unlink(missing_ok=True)
        _prune_plugin_dir(P)
    if not ok:
        return False, f"hermes plugins disable failed: {out}"
    if plugin_listed_enabled(P) or plugin_enabled(P):
        return False, f"hermes plugins disable returned 0 but {PLUGIN} is still on plugins.enabled"
    return True, "disabled via hermes plugins disable" + (" (plugin files restored temporarily)" if restored else "")


def _prune_plugin_dir(P: dict) -> None:
    """Drop __pycache__ and now-empty dirs under the plugin dir; anything else is kept."""
    if not P["plugin_dir"].exists():
        return
    for pycache in sorted(P["plugin_dir"].rglob("__pycache__"), reverse=True):
        shutil.rmtree(pycache)
    for d in sorted((p for p in P["plugin_dir"].rglob("*") if p.is_dir()), key=lambda p: len(p.parts),
                    reverse=True):
        if not any(d.iterdir()):
            d.rmdir()
    if not any(P["plugin_dir"].iterdir()):
        P["plugin_dir"].rmdir()


def cron_api(profile: Path):
    # Cron is per profile: point HERMES_HOME at the profile home *before* importing the store API.
    os.environ["HERMES_HOME"] = str(profile)
    sys.path.insert(0, str(agent_dir()))
    from cron import jobs as cj  # noqa: WPS433 (supported store API)
    return cj


def repo_commit() -> str:
    try:
        rev = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True,
                             check=True, stdin=subprocess.DEVNULL, timeout=30).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain"], capture_output=True,
                               text=True, stdin=subprocess.DEVNULL, timeout=30).stdout.strip()
        return rev + ("-dirty" if dirty else "")
    except Exception:
        return "unknown"


PAUSED_REASON = "installed paused (practice default); resume explicitly when ready"


def _create_job(cj, job: dict, failure_deliver, *, paused: bool = True):
    """Create one Ruby job. Jobs are created PAUSED unless the operator explicitly opted in (``--activate`` /
    ``--live``): a fresh install schedules nothing and makes no outbound call until then."""
    extra = {"timezone": job["timezone"]} if job.get("timezone") else {}   # Controls v4: Ruby's clock, pinned per job
    if paused:
        extra.update(paused=True, paused_reason=PAUSED_REASON)
    return cj.create_job(prompt="", schedule=job["schedule"], name=job["name"], deliver=job["deliver"],
                         script=job["script"], enabled_toolsets=job.get("enabled_toolsets", []),
                         no_agent=bool(job.get("no_agent", False)), failure_deliver=failure_deliver,
                         catch_up=False, **extra)


def _save(P: dict, manifest: dict) -> None:
    P["manifest"].write_text(json.dumps(manifest, indent=1), encoding="utf-8")


def mode_line(data: Path) -> str:
    """``mode shadow (ramp week1; set by install-default at …)`` — or why the config cannot be read. Read-only."""
    from ruby import paths as rpaths

    try:
        cfg = rpaths.load_config(data)
    except rpaths.ConfigError as exc:
        return f"config invalid: {exc}"
    return (f"mode {cfg['mode']} (ramp {cfg['ramp']}; set by {cfg.get('mode_set_by') or '-'} at "
            f"{cfg.get('mode_set_at') or '-'})")


def _install_mode_plan(data: Path, shadow: bool, live: bool = False) -> str:
    from ruby import paths as rpaths

    if (data / "config.json").exists():
        try:
            mode = rpaths.load_config(data)["mode"]
        except rpaths.ConfigError:
            mode = "invalid"
        return f"existing config.json kept (mode {mode})"
    if live:
        return "mode pilot (ramp week1, install --live: explicit live opt-in)"
    if shadow:
        return "mode shadow (practice mode, install --shadow)"
    return "mode shadow (practice mode, install default; live needs `install --live` or `mode pilot`)"


def _scheduler_safe(P: dict) -> bool:
    """Fail closed: every scheduler-touching command (install, upgrade, reschedule, uninstall, status, verify) first
    proves Ruby's scheduler guard can read the profile cron store safely. A guard that cannot even load on this
    platform (e.g. a POSIX-only lock primitive on native Windows) refuses with a reason instead of a traceback, and
    nothing is written."""
    try:
        from ruby import ideas
    except ImportError as exc:
        print(f"REFUSED: Ruby scheduler guard unavailable on this platform ({os.name}: "
              f"{type(exc).__name__}: {exc}); nothing was changed")
        return False
    try:
        ideas.snapshot(P["profile"])
    except ideas.IdeasError as exc:
        print(f"REFUSED: unsafe or unreadable Ruby scheduler ({exc.code})")
        return False
    except (AttributeError, NotImplementedError, OSError) as exc:   # POSIX-only flag/call on this platform
        print(f"REFUSED: unsafe or unreadable Ruby scheduler (platform_unsupported: {type(exc).__name__})")
        return False
    return True


def install(home: Path, dry: bool, shadow: bool = False, live: bool = False, activate: bool = False) -> int:
    """Fresh install. Default = practice (shadow) mode with every Ruby job created PAUSED: nothing runs, nothing is
    sent and no outbound call is made until the operator opts in (``--activate`` resumes-on-create the jobs;
    ``--live`` additionally starts in pilot at the week-1 ramp and implies ``--activate``)."""
    activate = activate or live
    P = paths(home)
    if not _scheduler_safe(P):
        return 2
    from ruby import ideas
    if (P["data"] / ideas.DIRNAME).exists():
        print("REFUSED: unarchived Ideas state; reconcile before reinstall")
        return 2
    S = spec()
    if not P["profile"].is_dir():
        print(f"REFUSED: profile {PROFILE!r} does not exist at {P['profile']} (create the profile first)")
        return 2
    if P["manifest"].exists():
        print(f"REFUSED: already installed (manifest {P['manifest']}). Use upgrade, or uninstall first.")
        return 2
    problems = []
    for dst_s, src in targets(P).items():
        dst = Path(dst_s)
        if dst.exists() and sha(dst) != sha(src):
            problems.append(f"file exists and differs: {dst}")
    if P["root_plugin"].exists():
        problems.append(f"{PLUGIN} is installed in the root plugins dir ({P['root_plugin']}); it must be ruby-only")
    cj = cron_api(P["profile"])
    existing = list(ideas.snapshot(P["profile"]).values())
    tagged = [j["id"] for j in existing if str(j.get("name", "")).startswith(S["tag"])]
    if tagged:
        problems.append(f"jobs already carry the {S['tag']} tag: {tagged}")
    if problems:
        print("REFUSED:\n  " + "\n  ".join(problems))
        return 2
    plan = [f"copy {src.relative_to(REPO)} -> {dst}" for dst, src in targets(P).items()]
    plan.append(f"config: {_install_mode_plan(P['data'], shadow, live)}")
    plan.append(f"enable plugin {PLUGIN} for profile {PROFILE} only ({with_profile_home(P['profile'], 'hermes plugins enable ' + PLUGIN)})")
    state = "active (explicit opt-in)" if activate else "PAUSED until explicit opt-in"
    plan += [f"create job {j['name']!r} ({j['schedule']}, deliver {j['deliver']}, no_agent {j.get('no_agent')}, {state})"
             for j in S["jobs"]]
    if dry:
        print("DRY RUN\n  " + "\n  ".join(plan) + f"\n  baseline jobs in profile store: {len(existing)}")
        return 0

    ts = stamp()
    P["data"].mkdir(parents=True, exist_ok=True)
    snapshot = None
    if P["jobs_json"].exists():
        P["backups"].mkdir(parents=True, exist_ok=True)
        snapshot = P["backups"] / f"jobs-before-ruby-{ts}.json"
        shutil.copy2(P["jobs_json"], snapshot)
    manifest = {"installed_at": datetime.now().astimezone().isoformat(timespec="seconds"), "repo": str(REPO),
                "commit": repo_commit(), "hermes_home": str(home), "profile": PROFILE,
                "cron_snapshot": str(snapshot) if snapshot else None,
                "baseline_job_ids": sorted(j["id"] for j in existing), "files": {}, "jobs": {},
                "upgrade_backups": []}
    _save(P, manifest)  # first, and after every step: a partial install is always uninstallable
    print(f"config: {_install_mode_plan(P['data'], shadow, live)}")
    from ruby import paths as rpaths
    rpaths.install_config(P["data"], shadow=shadow, live=live, now=datetime.now().astimezone())  # keeps existing
    for dst_s, src in targets(P).items():
        dst = Path(dst_s)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        manifest["files"][str(dst)] = sha(dst)
        _save(P, manifest)
    with cj.use_cron_store(P["profile"]):
        for job in S["jobs"]:
            rec = _create_job(cj, job, S.get("failure_deliver"), paused=not activate)
            manifest["jobs"][job["key"]] = rec["id"]
            _save(P, manifest)
    _enable_plugin(P, manifest)
    if not activate:
        print("jobs: created PAUSED (practice default). Nothing runs until you opt in: "
              f"{with_profile_home(P['profile'], 'hermes cron resume <job id>')} for each job listed below.")
    return verify_installed(home, cj)


def _enable_plugin(P: dict, manifest: dict) -> None:
    ok, out = plugin_cli(P["profile"], "enable")
    manifest["plugin"] = {"name": PLUGIN, "enabled_via_cli": ok}
    _save(P, manifest)
    if not ok:
        print(f"plugin enable failed: {out}")


def verify_installed(home: Path, cj=None) -> int:
    P = paths(home)
    if not _scheduler_safe(P):
        return 1
    from ruby import ideas
    m = json.loads(P["manifest"].read_text(encoding="utf-8"))
    want_jobs = {j["key"]: j for j in spec()["jobs"]}
    cj = cj or cron_api(P["profile"])
    bad = []
    for f, h in m["files"].items():
        if not Path(f).exists() or sha(Path(f)) != h:
            bad.append(f"file missing/changed: {f}")
    expected_files = set(targets(P))
    if set(m["files"]) != expected_files:
        bad.append(f"installed file set differs from repo package: "
                   f"missing {sorted(expected_files - set(m['files']))}, extra {sorted(set(m['files']) - expected_files)}")
    pending: list = []
    with cj.use_cron_store(P["profile"]):
        stored = ideas.snapshot(P["profile"])
        for key, want in want_jobs.items():
            jid = m["jobs"].get(key)
            j = stored.get(jid)
            if j is None:
                bad.append(f"job missing: {key} {jid}")
                continue
            expr = (j.get("schedule") or {}).get("expr")
            for field in JOB_FIELDS:
                if field in want and j.get(field) != want[field]:
                    if field == "timezone" and j.get(field) is None:
                        pending.append(f"job {jid} timezone not pinned yet")   # v4: `rubyctl reschedule` pins it
                        continue
                    bad.append(f"job {jid} {field}={j.get(field)!r} want {want[field]!r}")
            if expr != want["schedule"]:
                if key == "tick" and expr == LEGACY_TICK:
                    pending.append(f"job {jid} still on the legacy grid {expr!r}")   # narrower grid, gated by hours
                else:
                    bad.append(f"job {jid} schedule={expr!r} want {want['schedule']!r}")
        if not ideas.runner_installed(P["profile"]):
            bad.append("missing or changed packaged Ideas runner")
        idea_jobs = []
        try:
            reg = ideas.load_registry(P["data"])
            for row in reg["routines"]:
                if ideas.ownership(row, stored)[0] != "ok" or stored[row["job_id"]]["enabled"] != row["enabled"]:
                    bad.append(f"Ideas job missing or changed: {row['id']}")
                else:
                    idea_jobs.append(row["job_id"])
            if reg.get("pending") is not None:
                bad.append("interrupted Ideas commit")
        except ideas.IdeasError:
            bad.append("Ideas registry unreadable")
        expected_ids = [*m["baseline_job_ids"], *m["jobs"].values(), *idea_jobs]
        if set(stored) != set(expected_ids) or len(expected_ids) != len(set(expected_ids)):
            bad.append("profile job IDs differ from baseline, manifest and verified Ideas ownership")
        total = len(stored) - len(idea_jobs)
    if pending:
        print("NOTE reschedule pending (run `rubyctl reschedule`): " + "; ".join(pending))
    expected = len(m["baseline_job_ids"]) + len(m["jobs"])
    print(f"installed: {len(m['files'])} files in {P['scripts']}, jobs {m['jobs']} (commit {m.get('commit')})")
    print(f"profile job count {total} (baseline {len(m['baseline_job_ids'])} + ruby {len(m['jobs'])} = {expected})"
          + (f"; plus {len(idea_jobs)} Ideas routine job(s)" if idea_jobs else ""))
    print(f"hold: {'ON' if P['hold'].exists() else 'off'}")
    print(mode_line(P["data"]))
    enabled = plugin_enabled(P)
    print(f"plugin {PLUGIN}: {'enabled' if enabled else 'NOT enabled'} in {P['config_yaml']}")
    if not enabled:
        bad.append(f"plugin not enabled for profile {PROFILE}: {PLUGIN}")
    if P["root_plugin"].exists():
        bad.append(f"{PLUGIN} also present in the root plugins dir: {P['root_plugin']}")
    if total != expected:
        bad.append(f"profile job count {total} != expected {expected}")
    if bad:
        print("VERIFY FAILED:\n  " + "\n  ".join(bad))
        return 1
    print("VERIFY OK")
    return 0


def reschedule(home: Path, dry: bool) -> int:
    """Controls v4 (P1.4): bring the schedule and timezone of Ruby's EXISTING jobs to ``jobs/jobs.json`` (the full-day
    tick grid, Ruby's clock pinned per job) through the supported cron API (``update_job``). A separate, explicit
    operator step (``upgrade`` never touches existing jobs). Prints one line per job; ``--dry-run`` changes nothing."""
    P = paths(home)
    if not _scheduler_safe(P):
        return 2
    S = spec()
    manifest = json.loads(P["manifest"].read_text(encoding="utf-8"))
    cj = cron_api(P["profile"])
    from ruby import ideas
    stored = ideas.snapshot(P["profile"])
    plan = []
    with cj.use_cron_store(P["profile"]):
        for job in S["jobs"]:
            jid = manifest["jobs"].get(job["key"])
            cur = stored.get(jid)
            if cur is None:
                print(f"REFUSED: job missing: {job['key']} {jid} (run upgrade first)")
                return 2
            have = ((cur.get("schedule") or {}).get("expr"), cur.get("timezone"))
            want = (job["schedule"], job.get("timezone"))
            if have != want:
                plan.append((jid, job, have, want))
        print(("DRY RUN RESCHEDULE" if dry else "RESCHEDULE") + (" (nothing to do)" if not plan else ""))
        for jid, job, have, want in plan:
            print(f"  reschedule job {job['key']} {jid}: {have[0]!r} tz {have[1]!r} -> {want[0]!r} tz {want[1]!r}")
        if dry:
            return 0
        for jid, job, have, want in plan:
            upd = {"schedule": want[0]}
            if want[1]:
                upd["timezone"] = want[1]
            if cj.update_job(jid, upd) is None:
                print(f"FAILED: update_job {jid}")
                return 1
            got = cj.get_job(jid)
            if ((got.get("schedule") or {}).get("expr"), got.get("timezone")) != want:
                print(f"FAILED: readback {jid}")
                return 1
    print("RESCHEDULE OK" if not dry else "")
    return 0


def upgrade(home: Path, dry: bool, force: bool) -> int:
    P = paths(home)
    if not _scheduler_safe(P):
        return 2
    S = spec()
    if not P["manifest"].exists():
        print("REFUSED: upgrade requires an existing manifest-based install")
        return 2
    manifest = json.loads(P["manifest"].read_text(encoding="utf-8"))
    current = targets(P)
    conflicts, actions = [], []
    for dst_s, src in current.items():
        dst, expected = Path(dst_s), manifest["files"].get(dst_s)
        if dst.exists():
            actual = sha(dst)
            if expected and actual != expected and not force:
                conflicts.append(f"edited since install: {dst}")
            elif not expected and actual != sha(src) and not force:
                conflicts.append(f"unmanaged file differs: {dst}")
            actions.append(f"replace {dst}" if actual != sha(src) else f"keep {dst}")
        else:
            actions.append(f"copy {src} -> {dst}")
    retired = [f for f in manifest["files"] if f not in current]
    actions += [f"retire {f}" for f in retired]
    cj = cron_api(P["profile"])
    from ruby import ideas
    existing = ideas.snapshot(P["profile"])
    missing = [j for j in S["jobs"] if manifest["jobs"].get(j["key"]) not in existing]
    actions += [f"create job {j['name']!r}" for j in missing]
    if not plugin_enabled(P):
        actions.append(f"enable plugin {PLUGIN} for profile {PROFILE} only")
    if conflicts:
        print("REFUSED:\n  " + "\n  ".join(conflicts) + "\n  (re-run with --force to back up and replace)")
        return 2
    if dry:
        print("DRY RUN UPGRADE\n  " + "\n  ".join(actions))
        return 0

    ts = stamp()
    backup_root = P["data"] / "upgrade-backups" / ts
    cron_snapshot = None
    if P["jobs_json"].exists():
        P["backups"].mkdir(parents=True, exist_ok=True)
        cron_snapshot = P["backups"] / f"jobs-before-ruby-upgrade-{ts}.json"
        shutil.copy2(P["jobs_json"], cron_snapshot)

    def backup(dst: Path) -> None:
        base = _base(P, dst)
        b = backup_root / base / dst.relative_to(P[base])
        b.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dst, b)

    for dst_s, src in current.items():
        dst = Path(dst_s)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists() and sha(dst) != sha(src):
            backup(dst)
        if not dst.exists() or sha(dst) != sha(src):
            shutil.copy2(src, dst)
        manifest["files"][dst_s] = sha(dst)
        _save(P, manifest)
    for f in retired:
        p = Path(f)
        if p.exists():
            backup(p)
            _unlink(p)
        manifest["files"].pop(f, None)
        _save(P, manifest)
    with cj.use_cron_store(P["profile"]):
        for job in missing:
            manifest["jobs"][job["key"]] = _create_job(cj, job, S.get("failure_deliver"))["id"]
            _save(P, manifest)
    if not plugin_enabled(P):
        _enable_plugin(P, manifest)
    manifest.update(repo=str(REPO), commit=repo_commit(),
                    upgraded_at=datetime.now().astimezone().isoformat(timespec="seconds"))
    manifest["upgrade_backups"].append({"at": manifest["upgraded_at"],
                                        "cron_snapshot": str(cron_snapshot) if cron_snapshot else None,
                                        "scripts": str(backup_root) if backup_root.exists() else None})
    _save(P, manifest)
    print(f"upgrade backups: {backup_root if backup_root.exists() else 'none (no file changed)'}; "
          f"cron snapshot: {cron_snapshot}")
    from ruby import paths as rpaths
    try:  # upgrade never writes config.json: whatever mode the install had, it keeps
        kept = rpaths.load_config(P["data"])["mode"]
    except rpaths.ConfigError:
        kept = "unchanged (config invalid)"
    print(f"mode kept: {kept}")
    return verify_installed(home, cj)


def _ideas_job_ids(cj, data: Path) -> list[str]:
    """Ideas engine v1 routine jobs Ruby still owns: listed in Ruby's own registry AND exactly as Ruby set them up
    (``ruby.ideas.ownership`` == ok). A tag-alike job, a hand-edited (drifted) one or any other job is never touched."""
    from ruby import ideas
    jobs = ideas.snapshot(data.parent)
    reg = ideas.load_registry(data)
    if reg.get("pending") is not None:
        raise ideas.IdeasError("registry_pending")
    return [r["job_id"] for r in reg["routines"] if ideas.ownership(r, jobs)[0] == "ok"]


def uninstall(home: Path, dry: bool) -> int:
    P = paths(home)
    if not _scheduler_safe(P):
        return 2
    from ruby import ideas
    try:
        if ideas.load_registry(P["data"]).get("pending") is not None:
            print("REFUSED: interrupted Ideas operation; reconcile before uninstall")
            return 2
        if dry or not P["manifest"].exists():
            return _uninstall(P, dry)
        # Windows cannot move a file another process holds open: refuse before any job or file is removed.
        busy = busy_state_files([P["data"] / n for n in STATE_NAMES + LEGACY_STATE_NAMES if (P["data"] / n).exists()])
        if busy:
            print("REFUSED: Ruby state is in use by another process (Windows cannot move open files); nothing was "
                  "changed. Hold Ruby and pause its jobs (or stop the ruby profile's gateway), then retry:\n  "
                  + "\n  ".join(busy))
            return 2
        post: dict = {}
        with ideas._locked(P["data"]):
            rc = _uninstall(P, dry, post)
        return _finish_deferred(post, ideas.LOCK) if rc == 0 and post.get("ideas_dir") else rc
    except (ideas.IdeasError, OSError, AttributeError, RuntimeError, ValueError):
        print("UNINSTALL INCOMPLETE: cannot verify scheduler or archive; reconcile before retrying")
        return 1


def _uninstall(P: dict, dry: bool, post: dict | None = None) -> int:
    from ruby import ideas
    if not P["manifest"].exists():
        if (P["data"] / ideas.DIRNAME).exists():
            print("REFUSED: unarchived Ideas state without a manifest; reconcile before reinstall")
            return 2
        # Idempotent: a config still naming the plugin (files/manifest already gone) is cleaned up too.
        if not plugin_listed_enabled(P):
            print("nothing to uninstall (no manifest)")
            return 0
        if dry:
            print(f"DRY RUN\n  no manifest; disable stale plugin entry {PLUGIN} (hermes plugins disable)")
            return 0
        ok, detail = disable_plugin(P)
        print(f"no manifest; plugin {PLUGIN}: {detail}")
        if not ok:
            print(f"UNINSTALL INCOMPLETE: {PLUGIN} still on plugins.enabled in {P['config_yaml']}")
            return 1
        print(f"UNINSTALL OK: stale {PLUGIN} entry disabled; nothing else was installed")
        return 0
    m = json.loads(P["manifest"].read_text(encoding="utf-8"))
    state = [P["data"] / n for n in STATE_NAMES + LEGACY_STATE_NAMES if (P["data"] / n).exists()]
    if dry:
        print("DRY RUN\n  remove jobs " + ", ".join(m["jobs"].values())
              + "\n  remove Ideas routine jobs Ruby set up (registry-listed, unchanged; others are left alone)"
              + f"\n  disable plugin {PLUGIN} (hermes plugins disable, before its files are removed)"
              + "\n  remove files:\n    " + "\n    ".join(m["files"])
              + "\n  archive:\n    " + "\n    ".join(str(s) for s in state))
        return 0
    archive = P["archive"] / f"removed-{stamp()}"
    cj = cron_api(P["profile"])
    with ideas.store_transaction(cj, P["profile"]) as stored:
        idea_ids = _ideas_job_ids(cj, P["data"])
        baseline = set(m["baseline_job_ids"])
        targets = set(m["jobs"].values()) | set(idea_ids)
        standard = {j["key"]: j for j in spec()["jobs"]}
        for key, jid in m["jobs"].items():
            if key not in standard or (jid in stored and any(
                    stored[jid].get(k) != standard[key][k] for k in ("name", "script"))):
                raise ideas.IdeasError("job_drift")
        if targets & baseline or len(targets) != len(m["jobs"]) + len(idea_ids):
            raise ideas.IdeasError("job_drift")
        for jid, job in stored.items():
            if job.get("script") != ideas.RUNNER or jid in idea_ids:
                continue
            # Don't remove via a manifest alias, or strand a foreign job with an outbound failure route.
            if jid in targets or job.get("deliver") != "local" or job.get("failure_deliver") not in (None, "local"):
                raise ideas.IdeasError("job_drift")
        archive.mkdir(mode=0o700, parents=True)
        for jid in targets:
            if jid not in stored:
                continue  # never let remove_job fall back to a similarly named job
            current = ideas.snapshot(P["profile"])
            if ideas._canon(current.get(jid)) != ideas._canon(stored[jid]) or not cj.remove_job(jid):
                raise ideas.IdeasError("job_drift")
        if set(ideas.snapshot(P["profile"])) != set(stored) - targets:
            raise ideas.IdeasError("scheduler_error")
    # Disable first: the supported CLI resolves the plugin from its files, so they must still exist.
    plugin_ok, plugin_detail = disable_plugin(P)
    print(f"plugin {PLUGIN}: {plugin_detail}")
    for f, h in m["files"].items():
        p = Path(f)
        if not p.exists():
            continue
        if not plugin_ok and P["plugin_dir"] in p.parents:
            continue  # keep the plugin resolvable so a retried uninstall can still disable it
        if sha(p) != h:  # edited after install: keep a copy instead of deleting work
            base = _base(P, p)
            kept = archive / "modified-files" / base / p.relative_to(P[base])
            kept.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, kept)
        _unlink(p)
    if plugin_ok:
        _prune_plugin_dir(P)
    if P["package"].exists():
        for pycache in sorted(P["package"].rglob("__pycache__"), reverse=True):
            shutil.rmtree(pycache)
        # Remove now-empty package dirs bottom-up (subpackages first); anything left over is kept.
        for d in sorted((p for p in P["package"].rglob("*") if p.is_dir()), key=lambda p: len(p.parts),
                        reverse=True):
            if not any(d.iterdir()):
                d.rmdir()
        if not any(P["package"].iterdir()):
            P["package"].rmdir()
    for s in state:
        _archive_one(s, archive / s.name, post if s.name == ideas.DIRNAME else None, ideas.LOCK)
    jobs = ideas.snapshot(P["profile"])
    left = sorted(targets.intersection(jobs))
    deferred = post.get("ideas_dir") if post is not None else None
    if ((P["data"] / ideas.DIRNAME).exists() and deferred is None) or not (archive / ideas.DIRNAME).is_dir():
        print("UNINSTALL INCOMPLETE: Ideas archive not verified")
        return 1
    files_left = [f for f in m["files"] if Path(f).exists()]
    still_enabled = plugin_listed_enabled(P)
    print(f"archived Ruby state -> {archive}")
    print(f"profile job count now {len(jobs)} (baseline at install {len(m['baseline_job_ids'])})")
    if left or files_left or P["package"].exists() or P["plugin_dir"].exists() or still_enabled:
        print(f"UNINSTALL INCOMPLETE: jobs {left}, files {files_left}, package dir exists={P['package'].exists()}, "
              f"plugin dir exists={P['plugin_dir'].exists()}, plugin still on plugins.enabled={still_enabled}")
        return 1
    ok = ["UNINSTALL OK: verified Ruby jobs and package removed; plugin not enabled"]
    if any(job.get("script") == ideas.RUNNER for job in jobs.values()):
        ok.append("NOTE: unowned jobs still reference the removed Ideas runner; review them separately")
    if deferred is not None:
        post["ok"] = ok   # printed by uninstall() once the held Ideas lock is released and its dir removed
        return 0
    print("\n".join(ok))
    return 0


def _archive_one(src: Path, dst: Path, post: dict | None, lock_name: str) -> None:
    """Move one state entry into the archive. POSIX: ``shutil.move`` as before. Windows: a plain rename only (never
    shutil's copy-then-delete fallback, which leaves a half-deleted original beside a full copy when a file is held
    open), and for the Ideas directory, which uninstall archives while holding ``ideas/<lock>`` open (Windows cannot
    rename a directory with an open handle inside), the contents move now and the emptied directory plus its lock
    file are removed by :func:`_finish_deferred` right after the lock is released."""
    if not _windows():
        shutil.move(str(src), str(dst))
        return
    try:
        os.rename(src, dst)
        return
    except PermissionError:
        if post is None or not src.is_dir() or src.is_symlink():
            raise
    dst.mkdir(mode=0o700)
    for child in sorted(src.iterdir()):
        if child.name != lock_name:
            os.rename(child, dst / child.name)
    post["ideas_dir"] = src


def _finish_deferred(post: dict, lock_name: str) -> int:
    """Windows: drop the emptied Ideas directory once the uninstall's own lock handle is closed. Anything other than
    the lock file found there now was written after the archive (a concurrent Ideas writer): keep it and report."""
    d: Path = post["ideas_dir"]
    try:
        extra = sorted(c.name for c in d.iterdir() if c.name != lock_name)
        if extra:
            print(f"UNINSTALL INCOMPLETE: Ideas state written after the archive, kept in {d}: {extra}")
            return 1
        if (d / lock_name).exists():
            _unlink(d / lock_name)
        d.rmdir()
    except OSError as exc:
        print(f"UNINSTALL INCOMPLETE: emptied Ideas directory not removed ({type(exc).__name__}): {d}")
        return 1
    print("\n".join(post.get("ok") or []))
    return 0


def _patterns_reaudit(data: Path, now, apply: bool, as_json: bool) -> int:
    """S13.1 (F4): ``patterns reaudit [--apply]`` — find (dry run, default) or remove (``--apply``) ``missed`` evidence
    0.13.0 recorded from recurring / recurrence-unknown task moves, proven from the retained tick snapshots. Counts
    only; idempotent."""
    from ruby import dream as dr
    from ruby import learn
    from ruby import store as st

    if not (data / "ruby.db").exists():
        print(json.dumps({"checked": 0}) if as_json else "no store yet: nothing to reaudit")
        return 0
    try:
        bulk_min = int(dr.load_config(data)["learn"]["bulk_min"])
    except dr.ConfigError as exc:
        print(f"REFUSED: dream.json invalid: {exc}")
        return 2
    conn = st.open_store(data)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            rep = learn.reaudit(conn, now, bulk_min=bulk_min, apply=apply)
            conn.execute("COMMIT" if apply else "ROLLBACK")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    if as_json:
        print(json.dumps(rep, sort_keys=True))
        return 0
    head = "APPLIED" if apply else "DRY RUN (use --apply to remove)"
    print(f"{head}: reschedule-miss evidence checked {rep['checked']}, false {rep['false']}, kept {rep['kept']}, "
          f"unverifiable {rep['unverifiable']}")
    for pid, n in rep["patterns"].items():
        print(f"  {pid}  false misses {n}")
    return 0


def _patterns_deny_audit(data: Path, now, as_json: bool) -> int:
    """S14.5: ``patterns deny-audit [--json]`` — read-only. For each shipped need type (``patterns.OFFER_SHAPES``):
    ok, or blocked plus the deny *source categories* that block it; and the number of deny terms per source. Never
    prints a term."""
    from ruby import patterns as pt
    from ruby import store as st

    conn = st.open_store(data) if (data / "ruby.db").exists() else None
    try:
        rep = pt.deny_audit(pt.deny_terms(data, conn, now))
    finally:
        if conn is not None:
            conn.close()
    if as_json:
        print(json.dumps(rep, sort_keys=True))
        return 0
    width = max(len(nt) for nt in rep["need_types"])
    for nt, v in rep["need_types"].items():
        print(f"{nt:<{width}}  " + ("ok" if v["ok"] else "blocked by " + ", ".join(v["blocked_by"] or ["unknown"])))
    n_bad = sum(1 for v in rep["need_types"].values() if not v["ok"])
    print(f"{len(rep['need_types'])} need types: {len(rep['need_types']) - n_bad} ok, {n_bad} blocked")
    print("deny terms per source: " + ", ".join(f"{k}={v}" for k, v in rep["term_counts"].items()))
    return 0


def patterns_cmd(data: Path, rest: list[str], as_json: bool, include_all: bool, by: str | None,
                 apply: bool = False) -> int:
    """S13 learned need-patterns: ``list [--all] [--json]`` | ``export <file> [--all]`` | ``import <file>`` |
    ``retire <id>`` | ``learn-gym <outcomes.jsonl>`` (ruby-gym train-split outcomes; held-out refused) |
    ``deny-audit [--json]`` (S14.5: per shipped need type, ok / blocked and the blocking deny *source category* —
    never a term). Patterns are generic by construction; every import / export re-runs the genericness validator."""
    import getpass
    from datetime import datetime, timezone

    from ruby import patterns as pt
    from ruby import store as st

    usage = ("usage: rubyctl.py patterns list [--all] [--json] | export <file> [--all] | import <file> | "
             "retire <id> | learn-gym <outcomes.jsonl> | reaudit [--apply] [--json] | deny-audit [--json]")
    verbs = {"list": 1, "export": 2, "import": 2, "retire": 2, "learn-gym": 2, "reaudit": 1, "deny-audit": 1}
    if not rest or rest[0] not in verbs or len(rest) != verbs[rest[0]]:
        print(usage)
        return 2
    verb = rest[0]
    now = datetime.now(timezone.utc)
    if os.environ.get("RUBY_NOW"):
        now = datetime.fromisoformat(os.environ["RUBY_NOW"])
    if verb == "reaudit":
        return _patterns_reaudit(data, now, apply, as_json)
    if verb == "deny-audit":
        return _patterns_deny_audit(data, now, as_json)
    if verb in ("list", "export") and not (data / "ruby.db").exists():
        if verb == "list":
            print("[]" if as_json else "no patterns (no store yet)")
            return 0
    conn = st.open_store(data)
    try:
        deny = pt.deny_terms(data, conn, now)
        if verb == "list":
            rows = pt.listing(conn, include_retired=include_all)
            if as_json:
                print(json.dumps(rows, indent=1, sort_keys=True))
            elif not rows:
                print("no patterns")
            for r in rows if not as_json else []:
                print(f"{r['id']}  {r['status']:<9} {r['origin']:<4} conf={r['confidence']:.2f} "
                      f"+{r['useful'] + r['missed']}/-{r['not_useful']}/~{r['ignored']}  {r['need_type']:<20} "
                      f"{pt.describe_signals(r['signals'])}  [{','.join(r['lane_scope'])}]")
            return 0
        if verb == "export":
            pack = pt.export_pack(conn, include_retired=include_all, now=now, deny=deny)
            Path(rest[1]).expanduser().write_text(json.dumps(pack, indent=1, sort_keys=True) + "\n")
            print(f"exported {len(pack['patterns'])} pattern(s) to {rest[1]}")
            return 0
        if verb == "import":
            try:
                doc = json.loads(Path(rest[1]).expanduser().read_text())
                conn.execute("BEGIN IMMEDIATE")
                res = pt.import_pack(conn, doc, now=now, deny=deny)
                conn.execute("COMMIT")
            except (OSError, ValueError) as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                print(f"REFUSED: {type(exc).__name__}: {exc}")
                return 2
            rej = ", ".join(f"{k}={v}" for k, v in sorted(res["rejected"].items())) or "none"
            print(f"imported {res['imported']}, updated {res['updated']}, unchanged {res['unchanged']}, "
                  f"rejected {sum(res['rejected'].values())} ({rej})")
            return 0
        if verb == "retire":
            if pt.retire(conn, rest[1], f"owner:{by or getpass.getuser()}"[:60], now):
                print(f"retired {rest[1]}")
                return 0
            print(f"no active pattern {rest[1]}")
            return 1
        conn.execute("BEGIN IMMEDIATE")
        try:
            res = pt.learn_gym_file(conn, Path(rest[1]).expanduser(), now)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        if res["refused"]:
            print(f"REFUSED: {res['refused']} (nothing learned)")
            return 2
        print(f"learned from {res['rows']} train row(s): evidence {json.dumps(res['evidence'], sort_keys=True)}, "
              f"new patterns {res['proposed']}")
        return 0
    finally:
        conn.close()


def facts_cmd(data: Path, rest: list[str], as_json: bool) -> int:
    """Inspect / delete learned-profile facts (spec §11). Local terminal only; never edits other profiles."""
    from datetime import datetime, timezone

    from ruby import learned
    from ruby import store as st

    if not rest or rest[0] not in ("list", "show", "forget") or (rest[0] != "list" and len(rest) != 2):
        print("usage: rubyctl.py facts list | show <id> | forget <id>")
        return 2
    verb = rest[0]
    if not (data / "ruby.db").exists():
        if verb == "list":
            print("[]" if as_json else "no facts (no store yet)")
            return 0
        print("no store")
        return 1
    conn = st.open_existing(data)
    if conn is None:
        print("REFUSED: store schema differs from this code (run a tick to migrate first)")
        return 2
    try:
        if verb == "list":
            rows = [dict(r) for r in learned.active_facts(conn)]
            if as_json:
                keep = ("id", "fact", "category", "topic", "source", "inferred", "lane", "local_only", "confidence",
                        "learned_at", "review_by")
                print(json.dumps([{k: r[k] for k in keep} for r in rows], indent=1))
            elif not rows:
                print("no facts")
            for r in rows if not as_json else []:
                kind = "inferred" if r["inferred"] else "answer"
                conf = f"{r['confidence']:.2f}" if r["confidence"] is not None else "-"
                print(f"{r['id']:>5}  {kind:<8} {r['source']:<16} {r['category']:<10} {r['lane'] or '-':<8} "
                      f"conf={conf}  {r['fact']}")
            return 0
        try:
            fid = int(rest[1])
        except ValueError:
            print("fact id must be an integer")
            return 2
        if verb == "show":
            row = learned.get(conn, fid)
            if row is None:
                print(f"no fact {fid}")
                return 1
            r = dict(row)
            r["kind"] = "inferred" if r["inferred"] else "answer"
            print(json.dumps(r, indent=1, sort_keys=True))
            return 0
        if learned.forget(conn, fid, datetime.now(timezone.utc)):
            print(f"forgotten {fid}")
            return 0
        print(f"no active fact {fid}")
        return 1
    finally:
        conn.close()


def admin_report(profile: Path) -> str:
    """``status`` / ``verify``: warn (never fail) when Ruby's home chat is a group and the bot is not an admin there
    (Telegram then drops reaction feedback). Read-only ``getChatMember``; never prints the token."""
    try:
        from ruby import sender
        return sender.group_admin_check(profile, timeout=5.0)[1]
    except Exception as exc:  # noqa: BLE001 — a diagnostic must never break status/verify
        return f"WARNING: telegram admin status unknown (error:{type(exc).__name__})"


def budgets_report(data: Path, now=None) -> str:
    """S6 budgets for ``status``: questions today vs 1/day, profile asks today vs 6/day and 2/target, in flight.
    Read-only: never creates or migrates the store."""
    from datetime import timezone

    from ruby import asks, questions
    from ruby import store as st

    if not (data / "ruby.db").exists():
        return "budgets: no store yet"
    conn = st.open_existing(data)
    if conn is None:
        return "budgets: store schema differs from this code"
    try:
        now = now or datetime.now(timezone.utc)
        try:
            acfg = asks.load(data)
        except asks.ConfigError:
            acfg = None
        b = asks.budget(conn, now, acfg)
        q = questions.questions_asked_today(conn, now)
    finally:
        conn.close()
    per = ", ".join(f"{t} {b['by_target'][t]}/{b['per_target_max']}" for t in asks.TARGETS)
    state = "off (no asks.json)" if acfg is None else ("enabled" if acfg["enabled"] else "disabled")
    return (f"budgets: questions {q}/{questions.DAILY_MAX} today; asks {b['used']}/{b['max']} today ({per}); "
            f"in flight {b['in_flight']}; asks {state}")


def router_budget_report(data: Path, now=None) -> str | None:
    """Monthly router spend cap line for ``status`` when ``budget_usd_month`` is configured. Read-only."""
    from datetime import timezone

    from ruby import router as rrouter

    try:
        rcfg = rrouter.load_config(data)
    except rrouter.ConfigError:
        return None
    cap = rcfg.get("budget_usd_month")
    if cap is None:
        return None
    now = now or datetime.now(timezone.utc)
    entry, err = rrouter.read_spend(rcfg, now=now, default_file=rcfg.get(rrouter.BUDGET_STATE_FILE_KEY))
    if err is not None or entry is None:
        return f"budget: unreadable ({err or 'budget_state_error'}) / ${float(cap):.2f} this month (UTC)"
    calls = int(entry["calls"])
    return f"budget: ${entry['usd']:.4f} / ${float(cap):.2f} this month (UTC); {calls} calls"


def prompt_report(data: Path) -> str:
    """S14.1 ``status`` line: the last judged tick's prompt budget (counts only). Read-only: never creates or migrates
    the store."""
    from ruby import store as st
    from ruby.schedule import to_local

    if not (data / "ruby.db").exists():
        return "prompt: no store yet"
    conn = st.open_existing(data)
    if conn is None:
        return "prompt: store schema differs from this code"
    try:
        row = conn.execute("SELECT started_at, band, records_total, records_shown, prompt_dropped, dropped_by_source, "
                           "profile_facts_total, profile_facts_shown, profile_chars FROM ticks "
                           "WHERE records_total IS NOT NULL ORDER BY started_at DESC, rowid DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    if row is None:
        return "prompt: no judged tick yet"
    try:
        by = json.loads(row["dropped_by_source"] or "{}")
    except ValueError:
        by = {}
    per = ", ".join(f"{k} {v}" for k, v in sorted(by.items(), key=lambda kv: (-kv[1], kv[0])) if v)
    when = to_local(datetime.fromisoformat(row["started_at"])).strftime("%Y-%m-%d %H:%M")
    return (f"prompt (last judged tick {when} {row['band'] or '-'}): records {row['records_shown']}/"
            f"{row['records_total']} shown, {row['prompt_dropped']} dropped{f' ({per})' if per else ''}; "
            f"profile {row['profile_facts_shown']}/{row['profile_facts_total']} facts, {row['profile_chars']} chars")


def follow_report(data: Path, now=None) -> str:
    """S14.4 ``status`` line: the last judged tick's thread block (counts only), follow-ups sent today and the
    commitments by state (live rows). Read-only: never creates or migrates the store."""
    from datetime import timezone

    from ruby import commitments
    from ruby import store as st
    from ruby.schedule import local_day_bounds

    if not (data / "ruby.db").exists():
        return "follow-through: no store yet"
    conn = st.open_existing(data)
    if conn is None:
        return "follow-through: store schema differs from this code"
    try:
        now = now or datetime.now(timezone.utc)
        lo, hi = local_day_bounds(now)
        row = conn.execute("SELECT thread_items_shown, thread_chars FROM ticks WHERE thread_items_shown IS NOT NULL "
                           "ORDER BY started_at DESC, rowid DESC LIMIT 1").fetchone()
        sent = conn.execute("SELECT count(*) FROM ticks WHERE followup = 1 AND outcome IN ('sent', 'unconfirmed', "
                            "'prepared') AND started_at >= ? AND started_at < ?", (st.iso(lo), st.iso(hi))).fetchone()[0]
        c = commitments.counts(conn, shadow=False)
    finally:
        conn.close()
    shown = f"{row['thread_items_shown']} items / {row['thread_chars']} chars" if row is not None else "none yet"
    return (f"follow-through: thread (last judged tick) {shown}; follow-ups sent {sent} today; commitments open "
            f"{c['open']}, kept {c['kept']}, missed {c['missed']}, done {c['done']}")


def questions_cmd(data: Path, rest: list[str], as_json: bool) -> int:
    """List Ruby's questions to the user (spec §11) and their state. Local terminal only."""
    from ruby import questions
    from ruby import store as st

    if rest != ["list"]:
        print("usage: rubyctl.py questions list [--json]")
        return 2
    conn = st.open_existing(data) if (data / "ruby.db").exists() else None
    rows = []
    if conn is not None:
        try:
            rows = questions.list_rows(conn)
        finally:
            conn.close()
    if as_json:
        print(json.dumps(rows, indent=1))
        return 0
    if not rows:
        print("no questions")
    for r in rows:
        print(f"{r['id']:>4} {r['tag'] or '-':<6} {r['state']:<9} {'shadow' if r['shadow'] else 'live':<6} "
              f"{r['lane']:<8} asked {r['asked_at']} answered {r['answered_at'] or '-'}  {r['text'] or '(withheld)'}")
    return 0


def asks_cmd(data: Path, rest: list[str], as_json: bool) -> int:
    """List Ruby's look-up-only asks to other profiles (spec §7b): routing and accounting only, never question or
    answer text."""
    from ruby import asks
    from ruby import store as st

    if rest != ["list"]:
        print("usage: rubyctl.py asks list [--json]")
        return 2
    conn = st.open_existing(data) if (data / "ruby.db").exists() else None
    rows = []
    if conn is not None:
        try:
            rows = asks.list_rows(conn)
        finally:
            conn.close()
    if as_json:
        print(json.dumps(rows, indent=1))
        return 0
    if not rows:
        print("no asks")
    for r in rows:
        print(f"{r['id']:>4} {r['target']:<9} {r['status']:<9} {r['reason'] or '-':<34} mode={r['mode'] or '-':<7} "
              f"ref={r['candidate_ref'] or '-'} tokens={r['tokens'] if r['tokens'] is not None else '-'}"
              f"{' cloud' if r['cloud'] else ''} facts={r['facts_added']} at {r['asked_at']}")
    return 0


def _count_json_files(directory: Path) -> int:
    """Count regular JSON files in one real directory without following symlinks or reading contents."""
    try:
        if not stat.S_ISDIR(directory.lstat().st_mode):
            return 0
        return sum(1 for entry in directory.iterdir()
                   if entry.name.endswith(".json") and stat.S_ISREG(entry.lstat().st_mode))
    except OSError:
        return 0


def intake_cmd(data: Path, rest: list[str], as_json: bool) -> int:
    """List configured external sidecar sources or show content-free intake queue counts."""
    from ruby import intake as intake_mod

    if rest not in (["list"], ["status"]):
        print("usage: rubyctl.py intake list|status [--json]")
        return 2
    try:
        config = intake_mod.load_config(data)
    except intake_mod.ConfigError as exc:
        print(f"intake config invalid: {exc}")
        return 2

    if rest == ["list"]:
        sources = [] if config is None else [
            {"source": name, **details} for name, details in sorted(config["sources"].items())
        ]
        if as_json:
            print(json.dumps(sources, indent=1, sort_keys=True))
        elif not sources:
            print("intake off (intake.json absent)" if config is None else "no configured intake sources")
        else:
            for source in sources:
                print(f"{source['source']}: live={source['live']} max_per_day={source['max_per_day']} "
                      f"counts_toward_precision={str(source['counts_toward_precision']).lower()} "
                      f"mute_namespace={source['mute_namespace']}")
        return 0

    statuses = []
    if config is not None:
        for name, source_cfg in sorted(config["sources"].items()):
            intake_root = data / "intake"
            root = intake_root / name
            try:
                safe_root = stat.S_ISDIR(intake_root.lstat().st_mode) and stat.S_ISDIR(root.lstat().st_mode)
            except OSError:
                safe_root = False
            if safe_root:
                pending = _count_json_files(root) + _count_json_files(root / "processing")
                done = _count_json_files(root / "done")
                rejected = _count_json_files(root / "rejected")
            else:
                pending = done = rejected = 0
            statuses.append({
                "source": name,
                "live": source_cfg["live"],
                "counts_toward_precision": source_cfg["counts_toward_precision"],
                "max_per_day": source_cfg["max_per_day"],
                "pending_files": pending,
                "done_files": done,
                "rejected_files": rejected,
            })
    report = {"enabled": config is not None, "sources": statuses}
    if as_json:
        print(json.dumps(report, indent=1, sort_keys=True))
    elif config is None:
        print("intake off (intake.json absent)")
    elif not statuses:
        print("intake enabled; no configured sources")
    else:
        for source in statuses:
            print(f"{source['source']}: pending={source['pending_files']} done={source['done_files']} "
                  f"rejected={source['rejected_files']} live={source['live']} "
                  f"counts_toward_precision={str(source['counts_toward_precision']).lower()}")
    return 0


def bench_cmd(data: Path, set_path: str | None, runs: int | None, baseline_only: bool, as_json: bool) -> int:
    """Judgment bench (spec §9.2): labelled set from the Ruby workspace (never the repo), local router only.
    Prints metrics only — no record content, no model text."""
    from ruby import bench, judge
    from ruby import paths as rpaths
    from ruby import router as rrouter

    try:
        jcfg = judge.load_config(data)
    except judge.ConfigError as exc:
        print(f"REFUSED: {exc}")
        return 2
    path = Path(set_path).expanduser() if set_path else bench.default_set_path(data, jcfg)
    if not path.exists():
        print(f"no labelled set at {path} (see docs/bench.md)")
        return 1
    try:
        cases = bench.load_cases(path)
    except bench.BenchError as exc:
        print(f"REFUSED: labelled set invalid: {exc}")
        return 2
    router = None
    if not baseline_only:
        try:
            rcfg = rrouter.load_config(data)
        except rrouter.ConfigError as exc:
            print(f"REFUSED: {exc} in {data} (local router only; or use --baseline-only)")
            return 2
        lease = rcfg.get("gpu_lease_path") or rpaths.gpu_lease_path(data)
        router = rrouter.Router(rcfg, gpu_lease=rrouter.file_gpu_lease(lease))
    report = bench.run(cases, router=router, runs=int(runs or jcfg["bench_runs"]),
                       deadline_s=bench.default_deadline(jcfg), home_addresses=jcfg["home_address"],
                       employee_names=jcfg["employee_names"])
    report["set_sha256"] = sha(path)
    if report.get("model") and getattr(router, "chain", None):   # R7: label which chain entry answered each run
        report["model"]["endpoints"] = dict(router.answered)
    if as_json:
        print(json.dumps(report, indent=1, sort_keys=True))
        return 0
    b = report["baseline"]
    print(f"cases {report['cases']}  labels {report['label_counts']}")
    print(f"baseline  accuracy {b['accuracy']}  false_send {b['false_send_rate']}  miss {b['miss_rate']}")
    m = report["model"]
    if m:
        print(f"model     runs {m['runs']} (unavailable {m['unavailable']})  invalid {m['invalid_rate']}  "
              f"validator {m['validator_rejection_rate']}")
        print(f"          accuracy {m['accuracy']}  false_send {m['false_send_rate']}  miss {m['miss_rate']}  "
              f"agreement {m['agreement']}  latency p50/p95 {m['latency_ms_p50']}/{m['latency_ms_p95']} ms")
        if "endpoints" in m:   # R7: router.json has fallbacks — say which machine answered (not always the primary)
            print(f"          answered by {m['endpoints']} (router.json fallback chain)")
    return 0


def mode_cmd(data: Path, rest: list[str], by: str | None) -> int:
    """The owner's mode switch (spec §9): records who/when. A fresh install starts in shadow (``install-default``;
    pilot only with ``install --live``);
    Ruby's automatic safety (``ruby.safety``) can only switch to shadow."""
    import getpass
    from datetime import timezone

    from ruby import paths as rpaths

    if not rest:
        print(mode_line(data))
        return 0 if not mode_line(data).startswith("config invalid") else 2
    if len(rest) != 1 or rest[0] not in rpaths.MODES:
        print(f"usage: rubyctl.py mode [{'|'.join(rpaths.MODES)}] [--by NAME]")
        return 2
    raw = rpaths.set_mode(data, rest[0], by=by or getpass.getuser(), now=datetime.now(timezone.utc).astimezone())
    print(f"mode {raw['mode']} set by {raw['mode_set_by']} at {raw['mode_set_at']} ({data / 'config.json'})")
    return 0


def rhythm_report(data: Path, now=None) -> str:
    """S15a Daily Rhythm: mode (configured / effective), slot times, budget, today's runs and paused slots."""
    from datetime import timezone

    from ruby import paths as rpaths, rhythm, store

    now = now or datetime.now(timezone.utc)
    try:
        rcfg = rhythm.load_config(data)
        cfg = rpaths.load_config(data)
    except (rhythm.ConfigError, rpaths.ConfigError) as exc:
        return f"rhythm config invalid: {exc}"
    eff = rhythm.effective_mode(rcfg, cfg)
    stamp = f"; set by {rcfg['mode_set_by']} at {rcfg['mode_set_at']}" if rcfg.get("mode_set_by") else ""
    lines = [f"rhythm mode {rcfg['mode']} (effective {eff}{stamp})"]
    for dt in rhythm.DAY_TYPES:
        slots = [f"{s} {rcfg['slots'][s][dt]}" for s in rhythm.SLOTS if rcfg["slots"][s][dt]]
        lines.append(f"rhythm {dt}: {' · '.join(slots) or 'none'}  budget {rcfg['budget'][dt]}/day")
    lines.append(f"rhythm morning_empty {rcfg['morning_empty']}  mute {rcfg['mute']['threshold']} of last "
                 f"{rcfg['mute']['last']} 👎")
    conn = store.open_existing(data)
    try:
        lines += [f"rhythm {x}" for x in rhythm.status(conn, rcfg, cfg, now)] if conn is not None else []
    finally:
        if conn is not None:
            conn.close()
    return "\n".join(lines)


def rhythm_cmd(data: Path, rest: list[str], by: str | None) -> int:
    """S15a Daily Rhythm: ``status`` | ``set-mode off|shadow|live`` | ``unmute <slot>``. Ships off; every mode
    switch is stamped (who/when) and appended to ``mode-history.jsonl``. Ruby's own mode is never changed here."""
    import getpass
    from datetime import timezone

    from ruby import rhythm, store

    verb = rest[0] if rest else "status"
    if verb == "status" and len(rest) <= 1:
        out = rhythm_report(data)
        print(out)
        return 2 if out.startswith("rhythm config invalid") else 0
    now = datetime.now(timezone.utc).astimezone()
    if verb == "set-mode" and len(rest) == 2 and rest[1] in rhythm.MODES:
        try:
            block = rhythm.set_mode(data, rest[1], by=by or getpass.getuser(), now=now)
        except rhythm.ConfigError as exc:
            print(f"REFUSED: {exc}")
            return 2
        print(f"rhythm mode {block['mode']} set by {block['mode_set_by']} at {block['mode_set_at']} "
              f"({data / 'config.json'})")
        return 0
    if verb == "unmute" and len(rest) == 2 and rest[1] in rhythm.SLOTS:
        conn = store.open_store(data)
        try:
            n = rhythm.unmute(conn, rest[1], now)
        finally:
            conn.close()
        print(f"rhythm {rest[1]} {'resumed' if n else 'was not paused'}")
        return 0
    print(f"usage: rubyctl.py rhythm [status | set-mode {'|'.join(rhythm.MODES)} [--by NAME] | "
          f"unmute {'|'.join(rhythm.SLOTS)}]")
    return 2


def dayplan_report(data: Path, now=None) -> str:
    """S16b Day Driver (shadow): mode, caps, today's plan counts."""
    from datetime import timezone

    from ruby import store
    from ruby.dayplan import driver

    now = now or datetime.now(timezone.utc)
    try:
        dcfg = driver.load_config(data)
    except driver.ConfigError as exc:
        return f"dayplan config invalid: {exc}"
    conn = store.open_existing(data)
    try:
        return "\n".join(driver.status(conn, dcfg, now, data=data))
    finally:
        if conn is not None:
            conn.close()


def dayplan_cmd(data: Path, rest: list[str], by: str | None, day: str | None) -> int:
    """S16b/S16c Day Driver: ``status`` | ``show [--date YYYY-MM-DD]`` | ``set-mode off|shadow|live`` |
    ``set-calendar <id>``. Ships off; ``live`` (level ask) needs Ruby's calendar id first; ``ask`` / ``act`` are
    refused. Every switch is stamped and logged."""
    import getpass
    from datetime import date as date_, timezone

    from ruby import store
    from ruby.dayplan import driver
    from ruby.schedule import to_local

    verb = rest[0] if rest else "status"
    if day is not None and verb != "show":
        print("--date applies to `dayplan show` only")
        return 2
    now = datetime.now(timezone.utc).astimezone()
    if verb == "status" and len(rest) <= 1:
        out = dayplan_report(data)
        print(out)
        return 2 if out.startswith("dayplan config invalid") else 0
    if verb == "show" and len(rest) == 1:
        try:
            local = date_.fromisoformat(day).isoformat() if day else to_local(now).date().isoformat()
        except ValueError:
            print(f"bad --date {day!r} (want YYYY-MM-DD)")
            return 2
        conn = store.open_existing(data)
        try:
            print("\n".join(driver.show(conn, local)) if conn is not None else f"no day plan for {local}")
        finally:
            if conn is not None:
                conn.close()
        return 0
    if verb == "set-mode" and len(rest) == 2:
        try:
            block = driver.set_mode(data, rest[1], by=by or getpass.getuser(), now=now)
        except driver.ConfigError as exc:
            print(f"REFUSED: {exc}")
            return 2
        print(f"dayplan mode {block['mode']} set by {block['mode_set_by']} at {block['mode_set_at']} "
              f"({data / 'config.json'})")
        return 0
    if verb == "set-calendar" and len(rest) == 2:
        try:
            block = driver.set_calendar(data, rest[1], by=by or getpass.getuser(), now=now)
        except driver.ConfigError as exc:
            print(f"REFUSED: {exc}")
            return 2
        print(f"dayplan calendar_id set ({len(block['calendar_id'])} chars) by {block['calendar_set_by']} at "
              f"{block['calendar_set_at']} ({data / 'config.json'})")
        return 0
    print(f"usage: rubyctl.py dayplan [status | show [--date YYYY-MM-DD] | set-mode {'|'.join(driver.MODES)} "
          f"[--by NAME] | set-calendar <id>@group.calendar.google.com [--by NAME]]  "
          f"({'/'.join(driver.REFUSED_MODES)} are not available)")
    return 2


def digest_cmd(data: Path) -> int:
    """On-demand shadow digest: posts to Ruby's bot exactly like the scheduled job (same caps). Counts only."""
    os.environ["RUBY_DATA"] = str(data)
    from ruby import digest_tick

    out = digest_tick.run(trigger="manual")
    print("digest " + " ".join(f"{k}={v}" for k, v in sorted(out.items())))
    return 0 if out.get("outcome") in ("ok", "partial", "empty", "capped") else 1


def dream_cmd(data: Path, rest: list[str], dry: bool, as_json: bool) -> int:
    """S12 dream cycle: ``status`` (last nights, stage outcomes and counts; read-only) or ``run --dry-run`` (what a
    fire now would do; read-only). The dream itself runs only from its cron job; there is no manual live run."""
    from datetime import timezone

    from ruby import dream
    from ruby import store as st

    if rest == ["run"]:
        if not dry:
            print("REFUSED: the dream runs from its cron job ([ruby] Dream); use `rubyctl.py dream run --dry-run`")
            return 2
        try:
            p = dream.plan(datetime.now(timezone.utc), data)
        except dream.ConfigError as exc:
            print(f"dream config invalid: {exc}")
            return 2
        if as_json:
            print(json.dumps(p, indent=1, sort_keys=True))
            return 0
        print(f"DRY RUN dream: window {p['window']} night {p['night'] or '-'} phase {p['phase']} "
              f"(enabled={p['enabled']}, hold={p['hold']})")
        print(f"  run status {p['run_status'] or '-'}; pending stages {', '.join(p['pending']) or 'none'}")
        if p.get("retry_pending"):   # G1 / F7: a model part is waiting for the model (retried about hourly)
            print(f"  retry pending (model unavailable earlier): {', '.join(p['retry_pending'])}")
        print(f"  external stages {', '.join(p['external_stages']) or 'none'}; pending "
              f"{', '.join(p['external_pending']) or 'none'}")
        print(f"  gpu lease {'HELD' if p['gpu_lease_held'] else 'free'}; router "
              f"{'configured' if p['router_configured'] else 'not configured (model stage skipped)'}")
        print("  nothing is sent overnight; nothing was written")
        return 0
    if rest != ["status"]:
        print("usage: rubyctl.py dream status [--json] | dream run --dry-run")
        return 2
    conn = st.open_existing(data) if (data / "ruby.db").exists() else None
    rows = []
    if conn is not None:
        try:
            rows = dream.status_rows(conn, data=data)
        finally:
            conn.close()
    if as_json:
        print(json.dumps({"runs": rows}, indent=1, sort_keys=True))
        return 0
    if not rows:
        print("no dream runs")
    for r in rows:
        print(f"{r['night']}  {r['display'] or '-':<8} {r['reason'] or '-':<14} attempts={r['attempts']} "
              f"wait_ms={r['wait_ms']} finished={r['finished_at'] or '-'}")
        for name, s in r["stages"].items():
            c = s["counts"]
            brief = {k: v for k, v in c.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
            if isinstance(c.get("retired"), dict):
                brief["retired"] = sum(c["retired"].values())
            extra = f" exit={s['exit_code']}" if s["exit_code"] is not None else ""
            print(f"  {name:<14} {s['status']:<11} {s['reason'] or '-':<16} {s['duration_ms'] or 0}ms"
                  f"{extra} " + " ".join(f"{k}={v}" for k, v in sorted(brief.items())))
    return 0


def bench_export_cmd(data: Path) -> int:
    """Shadow-digest labels -> ``<data>/bench/shadow-labelled.jsonl`` (S4 bench format; workspace only)."""
    from ruby import feedback
    from ruby import store as st

    conn = st.open_existing(data)
    if conn is None:
        print("no store at the current schema")
        return 1
    try:
        path = data / feedback.BENCH_EXPORT
        counts = feedback.export_bench(conn, path)
    finally:
        conn.close()
    print(f"bench export {path}: " + " ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return 0


def level_cmd(data: Path, rest: list[str], by: str | None, override: bool, as_json: bool) -> int:
    """S10 action levels: ``level`` shows each allowlisted type's level, who set it and its eligibility stats;
    ``level set <type> <practice|ask|act> [--by NAME] [--override]`` is the only way up (one step, recorded)."""
    import getpass
    from datetime import timezone

    from ruby import acting
    from ruby import store as st

    if rest and (rest[0] != "set" or len(rest) != 3):
        print("usage: rubyctl.py level [--json] | level set <action_type> <practice|ask|act> [--by NAME] [--override]")
        return 2
    now = datetime.now(timezone.utc)
    if rest:
        conn = st.open_store(data)
        try:
            try:
                row = acting.set_level(conn, rest[1], rest[2], by=by or getpass.getuser(), now=now, override=override)
            except acting.LevelError as exc:
                print(f"REFUSED: {exc}")
                return 2
        finally:
            conn.close()
        print(f"level {rest[1]} = {row['level']} (set by {row['set_by']} at {row['set_at']}"
              f"{', override recorded' if override else ''})")
        return 0
    conn = st.open_existing(data) if (data / "ruby.db").exists() else None
    if conn is None:
        rows = [{"action_type": t, "level": acting.DEFAULT_LEVEL, "set_by": "default", "set_at": None,
                 "eligibility": None} for t in acting.ACTION_TYPES]
    else:
        try:
            rows = [{"action_type": t, **acting.level_of(conn, t), "eligibility": acting.eligibility(conn, t, now)}
                    for t in acting.ACTION_TYPES]
        finally:
            conn.close()
    if as_json:
        print(json.dumps(rows, indent=1, sort_keys=True))
        return 0
    for r in rows:
        e = r["eligibility"]
        line = f"{r['action_type']:<22} {r['level']:<8} set by {r['set_by']} at {r['set_at'] or '-'}"
        if e and e["next"]:
            stats = " ".join(f"{k}={v}" for k, v in sorted(e["stats"].items()))
            line += (f"\n  -> {e['next']}: {'ELIGIBLE' if e['eligible'] else 'not yet'} ({stats}; "
                     f"needs {json.dumps(e['thresholds'], sort_keys=True)}"
                     f"{'; missing ' + ', '.join(e['missing']) if e['missing'] else ''})")
        print(line)
    return 0


def hands_undo_cmd(data: Path, rest: list[str]) -> int:
    """``hands undo <undo_token>``: queue ``hands.undo`` (hands re-checks drift, then restores). Ruby never writes
    to Todoist itself."""
    from datetime import timezone

    from ruby import acting
    from ruby import store as st
    from ruby.hands import protocol
    from ruby.hands import queue as hqueue

    if len(rest) != 2 or not protocol.UNDO_TOKEN_RE.fullmatch(rest[1]):
        print("usage: rubyctl.py hands undo <undo_token>")
        return 2
    now = datetime.now(timezone.utc)
    conn = st.open_existing(data) if (data / "ruby.db").exists() else None
    if conn is not None:
        try:
            out = acting.undo(conn, data, token=rest[1], now=now, by="rubyctl")
        finally:
            conn.close()
        if out["undo"] != "unknown":
            print(f"undo {out['undo']}" + (f" (request {out['request_id']})" if out.get("request_id") else ""))
            return 0 if out["undo"] in ("requested", "already_requested") else 1
    try:
        rid = acting.enqueue_undo_token(acting.queue_root(data), rest[1], now)
    except hqueue.QueueUnavailable:
        print(f"REFUSED: hands queue not found at {acting.queue_root(data)} (rubyctl hands install)")
        return 2
    print(f"undo requested (request {rid}); hands processes it within a minute during Ruby's bands")
    return 0


def deferrals_cmd(data: Path, rest: list[str], as_json: bool, titles: bool) -> int:
    """S14 ``deferrals [--json] [--titles]``: the observe-phase read-out — tracked items with their deferral counts,
    hands moves and the generic feedback mute, plus the latest observe stage's counts. Read-only. Titles are looked
    up in the latest tick snapshot only with ``--titles`` (local terminal only; never written anywhere)."""
    from datetime import datetime, timezone

    from ruby import changes, judge
    from ruby import store as st

    if rest:
        print("usage: rubyctl.py deferrals [--json] [--titles]")
        return 2
    now = datetime.fromisoformat(os.environ["RUBY_NOW"]) if os.environ.get("RUBY_NOW") else datetime.now(timezone.utc)
    try:
        jcfg = judge.load_config(data)
    except judge.ConfigError as exc:
        print(f"REFUSED: judge.json invalid: {exc}")
        return 2
    conn = st.open_existing(data) if (data / "ruby.db").exists() else None
    if conn is None:
        rep = {"mode": jcfg["deferrals"], "deferral_min": jcfg["deferral_min"], "tracked": 0, "at_or_above": 0,
               "last_observe": None, "items": []}
    else:
        try:
            rep = changes.listing(conn, now, jcfg, titles=titles)
        finally:
            conn.close()
    if as_json:
        print(json.dumps(rep, indent=1, sort_keys=True))
        return 0
    lo = rep["last_observe"] or {}
    print(f"deferrals mode {rep['mode']} (deferral_min {rep['deferral_min']}): tracked {rep['tracked']}, "
          f"at or above {rep['at_or_above']}")
    if lo:
        print(f"last observe {lo.get('night')} {lo.get('status')}: snapshots {lo.get('snapshots')}, deferrals "
              f"{lo.get('deferrals')}, sweeps {lo.get('sweeps')}, ruby moves {lo.get('ruby_moves')}, skipped "
              f"{json.dumps(lo.get('skipped') or {}, sort_keys=True)}"
              + (" (no snapshots)" if lo.get("no_snapshots") else ""))
    else:
        print("no observe stage has run yet")
    for i in rep["items"]:
        if not i["deferrals"] and not i["ruby_moves"]:
            continue
        flags = ("  >=min" if i["at_or_above"] else "") + ("  muted" if i["muted"] else "")
        line = (f"{i['ref']:<28} {i['lane']:<8} deferrals {i['deferrals']:<3} last {i['last_deferred_at'] or '-'}  "
                f"ruby_moves {i['ruby_moves']}{flags}")
        if titles:
            line += f"  {i.get('title') or '(not in latest snapshot)'}"
        print(line)
    return 0


def goals_cmd(argv: list[str]) -> int:
    """Goals Slice 1 for the operator: the same verbs as ``ruby_goals.py`` (actor ``controls``: the human, so every
    write is ``told``) plus ``import [--apply]`` of P0 goal folders (dry run by default). Never creates or migrates the
    store; writes need ``controls/goals.json`` on. Human lines, or ``--json`` for the document."""
    import ruby_goals

    rest, opts, i = [], {"--data-dir": None, "--hermes-home": None}, 0
    as_json = False
    while i < len(argv):
        t = argv[i]
        key = t.split("=", 1)[0]
        if t == "--json":
            as_json = True
        elif key in opts and "=" in t:
            opts[key] = t.split("=", 1)[1]
        elif key in opts and i + 1 < len(argv):
            opts[key] = argv[i + 1]
            i += 1
        else:
            rest.append(t)
        i += 1
    home = Path(opts["--hermes-home"] or default_hermes_home()).expanduser().resolve()
    data = Path(opts["--data-dir"]).expanduser() if opts["--data-dir"] else paths(home)["data"]
    doc, _rc = ruby_goals.run_safe(rest, actor="controls", data=data)
    if as_json:
        print(json.dumps(doc, sort_keys=True))
    elif doc.get("ok"):
        lines = doc["lines"] if "lines" in doc else [doc["line"]]
        print("\n".join(lines) if lines else "no goals")
    elif doc.get("code") == "usage":
        print("usage: rubyctl.py goals list|show|create|update|progress|note|milestone-add|milestone-done|complete|"
              "delete|import [options] [--json] [--data-dir DIR]   (options: see ruby_goals.py)")
    else:
        print(f"REFUSED: {doc['code']}")
    return 0 if doc.get("ok") else 2


def main() -> int:
    _safe_console()
    if sys.argv[1:2] == ["goals"]:   # its own option set (goal options would trip the shared parser below)
        return goals_cmd(sys.argv[2:])
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["install", "upgrade", "reschedule", "uninstall", "status", "verify", "hold", "unhold", "facts",
                                        "bench", "mode", "digest", "bench-export", "questions", "asks", "intake",
                                        "dream", "level", "hands", "patterns", "deferrals", "rhythm",
                                        "dayplan"])
    ap.add_argument("rest", nargs="*", help="facts: list | show <id> | forget <id>; mode: pilot | shadow; "
                                            "questions / asks: list; intake: list | status; "
                                            "dream: status | run --dry-run; level: [set <type> <level>]; "
                                            "hands: install | upgrade | status | verify | uninstall | undo <token>; "
                                            "rhythm: status | set-mode off|shadow|live | unmute <slot>; "
                                            "dayplan: status | show [--date D] | set-mode off|shadow|live | set-calendar ID")
    ap.add_argument("--date", dest="day", help="dayplan show: local date YYYY-MM-DD (default today)")
    ap.add_argument("--by", help="mode / level / rhythm set: who is switching (default: the OS user)")
    ap.add_argument("--override", action="store_true",
                    help="level set: record an explicit owner level-up although the eligibility stats are not met")
    ap.add_argument("--data-dir", help="facts: Ruby data dir (default <hermes-home>/profiles/ruby/workspace)")
    ap.add_argument("--json", action="store_true", help="facts list / bench: JSON output")
    ap.add_argument("--all", dest="include_all", action="store_true", help="patterns list / export: include retired")
    ap.add_argument("--titles", action="store_true",
                    help="deferrals: show task titles from the latest tick snapshot (local terminal only)")
    ap.add_argument("--set", dest="bench_set", help="bench: labelled JSONL (default <data>/bench/labelled.jsonl)")
    ap.add_argument("--runs", type=int, help="bench: runs per case (default judge.json bench_runs = 5)")
    ap.add_argument("--baseline-only", action="store_true", help="bench: rule baseline only, no router calls")
    ap.add_argument("--hermes-home", default=str(default_hermes_home()),
                    help="Hermes root home (default ~/.hermes; Windows %%LOCALAPPDATA%%\\hermes)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true", help="patterns reaudit: remove the false evidence (default: dry run)")
    ap.add_argument("--force", action="store_true", help="upgrade: back up and replace files edited since install")
    ap.add_argument("--shadow", action="store_true",
                    help="install: start in practice (shadow) mode (the default; kept for explicitness)")
    ap.add_argument("--live", action="store_true",
                    help="install: explicit opt-in to live mode (pilot at the week-1 ramp) with active jobs")
    ap.add_argument("--activate", action="store_true",
                    help="install: create Ruby's jobs active instead of paused (explicit opt-in; mode unchanged)")
    a = ap.parse_args()
    if (a.shadow or a.live or a.activate) and a.cmd != "install":
        ap.error("--shadow/--live/--activate apply to install only "
                 "(use `rubyctl.py mode pilot|shadow` and `hermes cron resume` on an existing install)")
    if a.shadow and a.live:
        ap.error("--shadow and --live are exclusive")
    home = Path(a.hermes_home).expanduser().absolute()
    if a.cmd in ("install", "upgrade", "reschedule", "uninstall", "status", "verify") and home.resolve() != home:
        detail = ""
        if _windows():   # junctions, symlinks, subst drives and 8.3 short names (ABCDEF~1) all resolve away
            detail = f" ({home} resolves to {home.resolve()})"
        print("REFUSED: redirected Hermes home" + detail)
        return 2
    home = home.resolve()
    P = paths(home)
    data = Path(a.data_dir).expanduser() if a.data_dir else P["data"]
    if a.override and a.cmd != "level":
        ap.error("--override applies to `level set` only")
    if a.titles and a.cmd != "deferrals":
        ap.error("--titles applies to deferrals only")
    if a.cmd == "deferrals":
        return deferrals_cmd(data, a.rest, a.json, a.titles)
    if a.cmd == "level":
        return level_cmd(data, a.rest, a.by, a.override, a.json)
    if a.cmd == "patterns":
        return patterns_cmd(data, a.rest, a.json, a.include_all, a.by, apply=a.apply)
    if a.cmd == "hands":
        if a.rest[:1] == ["undo"]:
            return hands_undo_cmd(data, a.rest)
        import handsctl  # the ruby-hands profile skeleton (install | upgrade | status | verify | uninstall)
        return handsctl.hands_cmd(home, a.rest, a.dry_run, a.json, a.force)
    if a.cmd == "intake":
        return intake_cmd(data, a.rest, a.json)
    if a.cmd == "dream":
        return dream_cmd(data, a.rest, a.dry_run, a.json)
    if a.cmd == "facts":
        return facts_cmd(data, a.rest, a.json)
    if a.cmd == "questions":
        return questions_cmd(data, a.rest, a.json)
    if a.cmd == "asks":
        return asks_cmd(data, a.rest, a.json)
    if a.cmd == "bench":
        return bench_cmd(data, a.bench_set, a.runs, a.baseline_only, a.json)
    if a.cmd == "mode":
        return mode_cmd(data, a.rest, a.by)
    if a.cmd == "rhythm":
        return rhythm_cmd(data, a.rest, a.by)
    if a.cmd == "dayplan":
        return dayplan_cmd(data, a.rest, a.by, a.day)
    if a.cmd == "digest":
        return digest_cmd(data)
    if a.cmd == "bench-export":
        return bench_export_cmd(data)
    if a.rest:
        ap.error(f"unexpected arguments: {a.rest}")
    if a.cmd == "install":
        return install(home, a.dry_run, a.shadow, a.live, a.activate)
    if a.cmd == "reschedule":
        return reschedule(home, dry=a.dry_run)
    if a.cmd == "upgrade":
        return upgrade(home, a.dry_run, a.force)
    if a.cmd == "uninstall":
        return uninstall(home, a.dry_run)
    if a.cmd in ("status", "verify"):
        if not _scheduler_safe(P):
            return 1
        if not P["manifest"].exists():
            print("not installed")
            return 0 if a.cmd == "status" else 1
        rc = verify_installed(home)
        if a.cmd == "status":
            print(budgets_report(data))
            budget_line = router_budget_report(data)
            if budget_line:
                print(budget_line)
            print(prompt_report(data))
            print(follow_report(data))
            print(rhythm_report(data))
            print(dayplan_report(data))
        print(admin_report(P["profile"]))   # a warning only: never changes the exit code
        return rc
    if a.cmd == "hold":
        if not P["profile"].is_dir():
            print(f"REFUSED: profile {PROFILE!r} does not exist at {P['profile']}")
            return 2
        P["data"].mkdir(parents=True, exist_ok=True)
        P["hold"].write_text(datetime.now().astimezone().isoformat(timespec="seconds"))
        print(f"HOLD on: {P['hold']}")
        return 0
    if a.cmd == "unhold":
        P["hold"].unlink(missing_ok=True)
        print("HOLD off")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
