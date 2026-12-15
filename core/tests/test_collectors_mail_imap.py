"""Tests for the read-only IMAP mail collector, config validation, and snapshot wiring."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import pytest

from collector_helpers import ACCOUNTS, NOW, build_mail_db
from ruby import snapshot
from ruby.collectors import base, config as ccfg, mail, mail_imap, mailbody

USER = "zacha112233@gmail.com"
WRITE_CMDS = {"STORE", "COPY", "APPEND", "EXPUNGE", "MOVE"}


def _raw_msg(subject: str, sender: str, received_utc: datetime, body: str = "Hello there!",
             *, list_id: str | None = None, auto_submitted: str | None = None) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = USER
    msg["Subject"] = subject
    msg["Date"] = received_utc.strftime("%a, %d %b %Y %H:%M:%S +0000")
    if list_id:
        msg["List-Id"] = list_id
    if auto_submitted:
        msg["Auto-Submitted"] = auto_submitted
    msg.set_content(body)
    return bytes(msg)


def _imap_dt(dt: datetime) -> str:
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    u = dt.astimezone(timezone.utc)
    return f"{u.day:02d}-{months[u.month - 1]}-{u.year} {u.strftime('%H:%M:%S')} +0000"


class FakeIMAP:
    def __init__(self, messages: dict[str, dict], *, uidvalidity: str = "424242", fail_on: str | None = None):
        self.messages = messages
        self.uidvalidity = uidvalidity
        self.fail_on = fail_on
        self.calls: list[tuple] = []
        self.closed = False
        self.logged_out = False
        self.readonly: bool | None = None

    def login(self, user: str, password: str):
        self.calls.append(("LOGIN", user))
        if self.fail_on == "login":
            raise RuntimeError(f"auth failed for {password}")
        return ("OK", [b"logged in"])

    def select(self, mailbox: str = "INBOX", readonly: bool = False):
        self.calls.append(("SELECT", mailbox, readonly))
        self.readonly = readonly
        if self.fail_on == "select":
            raise RuntimeError("select boom")
        return ("OK", [str(len(self.messages)).encode()])

    def response(self, code: str):
        if code == "UIDVALIDITY":
            return ("UIDVALIDITY", [self.uidvalidity.encode()])
        return (code, [None])

    def uid(self, command: str, *args):
        cmd_upper = command.upper()
        self.calls.append(("UID", cmd_upper, *args))
        assert cmd_upper not in WRITE_CMDS, f"write command {cmd_upper} is forbidden"
        if self.fail_on == cmd_upper.lower():
            raise RuntimeError(f"{cmd_upper} boom")
        if cmd_upper == "SEARCH":
            matched = [
                uid for uid, m in self.messages.items()
                if (not m.get("seen", False)) or m.get("flagged", False)
            ]
            return ("OK", [" ".join(matched).encode()])
        if cmd_upper == "FETCH":
            uid, spec = args[0], args[1]
            assert "BODY.PEEK[]" in spec
            m = self.messages[uid]
            flags = []
            if m.get("seen"):
                flags.append("\\Seen")
            if m.get("flagged"):
                flags.append("\\Flagged")
            meta = (f'1 (UID {uid} FLAGS ({" ".join(flags)}) '
                    f'INTERNALDATE "{_imap_dt(m["received"])}" BODY[] {{{len(m["raw"])}}}').encode()
            return ("OK", [(meta, m["raw"]), b")"])
        raise AssertionError(f"unexpected uid command: {command}")

    def close(self):
        self.calls.append(("CLOSE",))
        self.closed = True
        return ("OK", [b"closed"])

    def logout(self):
        self.calls.append(("LOGOUT",))
        self.logged_out = True
        return ("BYE", [b"logout"])

    def __getattr__(self, name: str):
        if name.upper() in WRITE_CMDS:
            raise AssertionError(f"forbidden write method {name} accessed")
        raise AttributeError(name)


def _cfg(**overrides) -> dict:
    base_cfg = {
        "backend": "imap",
        "accounts": {USER: "personal"},
        "unmapped_lane": "work",
        "since_h": 24,
        "limit": 200,
        "bodies": {"enabled": True, "per_message_chars": 2000, "total_chars": 20000, "max_messages": 50},
        "imap": {
            "host": "imap.gmail.com",
            "port": 993,
            "ssl": True,
            "user": USER,
            "password_env": "RUBY_MAIL_APP_PASSWORD",
            "mailbox": "INBOX",
            "timeout_s": 20,
            "env_file": None,
        },
    }
    base_cfg.update(overrides)
    return base_cfg


def _sample_messages():
    now_utc = NOW.astimezone(timezone.utc)
    return {
        "101": {
            "received": now_utc - timedelta(hours=10),
            "seen": False,
            "flagged": False,
            "raw": _raw_msg("Dinner Saturday?", "A Friend <friend@pals.example>", now_utc - timedelta(hours=10),
                            "Are you free Saturday at 7?\n> quoted\n"),
        },
        "102": {
            "received": now_utc - timedelta(hours=2),
            "seen": True,
            "flagged": True,
            "raw": _raw_msg("Re: Quote for next week", "Boss <boss@client.example>", now_utc - timedelta(hours=2),
                            "Please confirm."),
        },
        "103": {
            "received": now_utc - timedelta(hours=5),
            "seen": True,
            "flagged": False,
            "raw": _raw_msg("Already read", "nobody@example.com", now_utc - timedelta(hours=5), "Ignore me."),
        },
        "104": {
            "received": now_utc - timedelta(hours=30),
            "seen": False,
            "flagged": True,
            "raw": _raw_msg("Too old", "old@example.com", now_utc - timedelta(hours=30), "Outside since_h."),
        },
        "105": {
            "received": now_utc - timedelta(hours=1),
            "seen": False,
            "flagged": False,
            "raw": _raw_msg("Digest", "news@list.example", now_utc - timedelta(hours=1), "Weekly digest",
                            list_id="<news.list.example>"),
        },
    }


def test_selects_unread_or_flagged_within_since_newest_first_and_limit(monkeypatch):
    fake = FakeIMAP(_sample_messages())
    monkeypatch.setattr(mail_imap, "connect_imap", lambda *a, **kw: fake)
    res = mail_imap.collect(_cfg(), NOW, env={"RUBY_MAIL_APP_PASSWORD": "app-pw"})
    assert res.coverage == {"source": "mail", "ok": True, "error": None, "n": 3}
    assert [r["ref"] for r in res.records] == [
        "mail:imap:424242:105",
        "mail:imap:424242:102",
        "mail:imap:424242:101",
    ]
    assert fake.readonly is True
    assert fake.closed and fake.logged_out
    fetch_specs = [c[3] for c in fake.calls if c[0] == "UID" and c[1] == "FETCH"]
    assert fetch_specs and all("BODY.PEEK[]" in s for s in fetch_specs)
    assert not any(c[0] == "UID" and c[1] in WRITE_CMDS for c in fake.calls)

    # Limit respected (newest first)
    fake2 = FakeIMAP(_sample_messages())
    monkeypatch.setattr(mail_imap, "connect_imap", lambda *a, **kw: fake2)
    res2 = mail_imap.collect(_cfg(limit=2), NOW, env={"RUBY_MAIL_APP_PASSWORD": "app-pw"})
    assert [r["ref"] for r in res2.records] == ["mail:imap:424242:105", "mail:imap:424242:102"]


def test_close_and_logout_always_called_on_errors(monkeypatch):
    for stage in ("login", "select", "search", "fetch"):
        fake = FakeIMAP(_sample_messages(), fail_on=stage)
        monkeypatch.setattr(mail_imap, "connect_imap", lambda *a, **kw: fake)
        res = mail_imap.collect(_cfg(), NOW, env={"RUBY_MAIL_APP_PASSWORD": "super-secret-password"})
        assert res.coverage["ok"] is False
        assert res.records == []
        assert fake.closed and fake.logged_out
        assert "super-secret-password" not in json.dumps(res.coverage)


def test_record_key_set_matches_apple_collector(tmp_path, monkeypatch):
    db = build_mail_db(tmp_path / "Envelope Index")
    apple_res = mail.collect(
        {"accounts": {"Home Mail Example": "personal"}, "unmapped_lane": "work", "since_h": 24, "limit": 100},
        NOW,
        open_index=lambda: mail.connect_ro(db),
        accounts=lambda uuids: ACCOUNTS,
        load_body=lambda rowid, url: None,
    )
    fake = FakeIMAP(_sample_messages())
    monkeypatch.setattr(mail_imap, "connect_imap", lambda *a, **kw: fake)
    imap_res = mail_imap.collect(_cfg(), NOW, env={"RUBY_MAIL_APP_PASSWORD": "app-pw"})
    assert apple_res.records and imap_res.records
    assert set(imap_res.records[0].keys()) == set(apple_res.records[0].keys())


def test_lane_mapping_ignore_and_unmapped(monkeypatch):
    for accounts, expected_lane in [
        ({USER: "business"}, "business"),
        ({}, "work"),
    ]:
        fake = FakeIMAP({"1": _sample_messages()["101"]})
        monkeypatch.setattr(mail_imap, "connect_imap", lambda *a, **kw: fake)
        res = mail_imap.collect(_cfg(accounts=accounts), NOW, env={"RUBY_MAIL_APP_PASSWORD": "app-pw"})
        assert len(res.records) == 1
        assert res.records[0]["lane"] == expected_lane
        assert res.records[0]["pointer_only"] is (expected_lane == "work")

    fake_ign = FakeIMAP({"1": _sample_messages()["101"]})
    monkeypatch.setattr(mail_imap, "connect_imap", lambda *a, **kw: fake_ign)
    res_ign = mail_imap.collect(_cfg(accounts={USER: "ignore"}), NOW, env={"RUBY_MAIL_APP_PASSWORD": "app-pw"})
    assert res_ign.records == []
    assert res_ign.coverage == {"source": "mail", "ok": True, "error": None, "n": 0}


def test_body_budget_statuses_and_uses_mailbody_extract(monkeypatch):
    calls = []
    real_extract = mailbody.extract

    def spy_extract(data):
        calls.append(data)
        return real_extract(data)

    monkeypatch.setattr(mailbody, "extract", spy_extract)

    # Normal + budget_exhausted
    fake = FakeIMAP(_sample_messages())
    monkeypatch.setattr(mail_imap, "connect_imap", lambda *a, **kw: fake)
    cfg = _cfg(bodies={"enabled": True, "per_message_chars": 10, "total_chars": 15, "max_messages": 2})
    res = mail_imap.collect(cfg, NOW, env={"RUBY_MAIL_APP_PASSWORD": "app-pw"})
    assert len(calls) == 2
    statuses = [r["body_status"] for r in res.records]
    assert statuses == ["ok", "ok", "budget_exhausted"]
    assert res.records[0]["body_truncated"] is True
    assert len(res.records[0]["body"]) == 10
    assert len(res.records[1]["body"]) == 5

    # Disabled
    fake_dis = FakeIMAP({"101": _sample_messages()["101"]})
    monkeypatch.setattr(mail_imap, "connect_imap", lambda *a, **kw: fake_dis)
    res_dis = mail_imap.collect(_cfg(bodies={"enabled": False}), NOW, env={"RUBY_MAIL_APP_PASSWORD": "app-pw"})
    assert res_dis.records[0]["body_status"] == "disabled"
    assert res_dis.records[0]["body"] is None


def test_missing_password_fails_without_login_attempt(monkeypatch, tmp_path):
    called = False

    def fail_connect(*a, **kw):
        nonlocal called
        called = True
        raise AssertionError("should not connect without password")

    monkeypatch.setattr(mail_imap, "connect_imap", fail_connect)
    res = mail_imap.collect(_cfg(), NOW, env={})
    assert res.coverage == {"source": "mail", "ok": False, "error": "no_password", "n": 0}
    assert res.records == []
    assert called is False

    # Also test reading from env_file
    env_file = tmp_path / ".env"
    env_file.write_text('RUBY_MAIL_APP_PASSWORD="from-file-pw"\n')
    fake = FakeIMAP({"101": _sample_messages()["101"]})
    monkeypatch.setattr(mail_imap, "connect_imap", lambda *a, **kw: fake)
    cfg_file = _cfg()
    cfg_file["imap"]["env_file"] = str(env_file)
    res_file = mail_imap.collect(cfg_file, NOW)
    assert res_file.coverage["ok"] is True
    assert len(res_file.records) == 1


def test_ref_is_stable_across_collects(monkeypatch):
    for _ in range(2):
        fake = FakeIMAP({"101": _sample_messages()["101"]}, uidvalidity="998877")
        monkeypatch.setattr(mail_imap, "connect_imap", lambda *a, **kw: fake)
        res = mail_imap.collect(_cfg(), NOW, env={"RUBY_MAIL_APP_PASSWORD": "app-pw"})
        assert res.records[0]["ref"] == "mail:imap:998877:101"


def test_config_validation_and_snapshot_wiring():
    # Existing apple config still works
    apple_cfg = ccfg.parse({"schema": ccfg.SCHEMA, "mail": {"accounts": {"Home": "personal"}, "since_h": 12}})
    assert apple_cfg["mail"]["backend"] == "apple"

    # Valid IMAP config
    imap_cfg = ccfg.parse({
        "schema": ccfg.SCHEMA,
        "mail": {
            "backend": "imap",
            "accounts": {USER: "personal"},
            "imap": {"user": USER},
        },
    })
    assert imap_cfg["mail"]["backend"] == "imap"
    assert imap_cfg["mail"]["imap"]["host"] == "imap.gmail.com"
    assert imap_cfg["mail"]["imap"]["port"] == 993

    # Invalid configs
    for bad_mail in [
        {"backend": "pop3"},
        {"unknown_key": 1},
        {"since_h": 0},
        {"since_h": "24"},
        {"backend": "imap", "imap": {"user": ""}},
        {"backend": "imap", "imap": {"user": USER, "host": ""}},
        {"backend": "imap", "imap": {"user": USER, "port": 70000}},
        {"backend": "imap", "imap": {"user": USER, "port": True}},
        {"backend": "imap", "imap": {"user": USER, "ssl": "yes"}},
        {"backend": "imap", "imap": {"user": USER, "password_env": "bad_lower"}},
        {"backend": "imap", "imap": {"user": USER, "extra": 1}},
    ]:
        with pytest.raises(ccfg.ConfigError):
            ccfg.parse({"schema": ccfg.SCHEMA, "mail": bad_mail})

    # Snapshot wiring
    called = []
    orig_imap = mail_imap.collect
    orig_apple = mail.collect
    try:
        mail_imap.collect = lambda sec, now: called.append("imap") or base.Result([], base.coverage("mail", True, None, 0))
        mail.collect = lambda sec, now: called.append("apple") or base.Result([], base.coverage("mail", True, None, 0))
        snapshot.default_collectors(imap_cfg)["mail"](imap_cfg["mail"], NOW)
        snapshot.default_collectors(apple_cfg)["mail"](apple_cfg["mail"], NOW)
        assert called == ["imap", "apple"]
    finally:
        mail_imap.collect = orig_imap
        mail.collect = orig_apple
