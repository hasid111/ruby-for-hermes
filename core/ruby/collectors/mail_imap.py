"""Read-only IMAP mail collector for Linux (and any non-Apple-Mail host).

Connects via ``imaplib.IMAP4_SSL`` (or ``IMAP4`` when ``ssl`` is false), opens the configured
mailbox strictly read-only (``select(..., readonly=True)``), fetches unread or flagged messages
within ``since_h`` using ``BODY.PEEK[]`` (never setting ``\\Seen``), and emits records with the
exact same shape as ``ruby.collectors.mail``.
"""
from __future__ import annotations

import email
import email.policy
import email.utils
import imaplib
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..schedule import TZ, to_utc
from . import base, mail

SOURCE = "mail"
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_INTERNALDATE_RE = re.compile(rb'INTERNALDATE\s+"([^"]+)"', re.I)


def connect_imap(host: str, port: int, ssl: bool, timeout: float):
    """Open an IMAP connection with the configured SSL mode and socket timeout."""
    if ssl:
        return imaplib.IMAP4_SSL(host, port, timeout=timeout)
    return imaplib.IMAP4(host, port, timeout=timeout)


def _emlx_wrap(raw: bytes | None) -> bytes | None:
    if not raw:
        return None
    return f"{len(raw)}\n".encode("ascii") + raw


def _extract_uidvalidity(client, sel_data) -> str:
    resp = getattr(client, "response", None)
    if callable(resp):
        try:
            _, uv = resp("UIDVALIDITY")
        except Exception:  # noqa: BLE001
            uv = None
        if uv and uv[0]:
            val = uv[0]
            return (val.decode("ascii", errors="ignore") if isinstance(val, bytes) else str(val)).strip() or "0"
    if sel_data and sel_data[0]:
        val = sel_data[0]
        return (val.decode("ascii", errors="ignore") if isinstance(val, bytes) else str(val)).strip() or "0"
    return "0"


def _extract_fetch_parts(msg_data) -> tuple[bytes, bytes] | None:
    for item in msg_data or ():
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            meta = bytes(item[0]) if isinstance(item[0], (bytes, bytearray)) else str(item[0]).encode("latin-1", "ignore")
            return meta, bytes(item[1])
    return None


def _parse_dt(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _received_dt(meta_bytes: bytes, msg) -> datetime | None:
    match = _INTERNALDATE_RE.search(meta_bytes)
    if match:
        dt = _parse_dt(match.group(1).decode("ascii", errors="ignore"))
        if dt is not None:
            return dt
    return _parse_dt(_safe_header(msg, "Date"))


def _safe_header(msg, name: str) -> str:
    try:
        val = msg.get(name)
    except Exception:  # noqa: BLE001
        return ""
    return "" if val is None else str(val)


def collect(cfg: dict, now: datetime, *, connect=None, env=None) -> base.Result:
    imap_cfg = cfg.get("imap") or {}
    password_env = imap_cfg.get("password_env", "RUBY_MAIL_APP_PASSWORD")
    env_file = imap_cfg.get("env_file")
    password = base.env_value(password_env, env=env, env_file=Path(env_file) if env_file else None)
    if not password:
        return base.failed(SOURCE, "no_password")

    host = str(imap_cfg.get("host") or "imap.gmail.com")
    port = int(imap_cfg.get("port", 993))
    use_ssl = bool(imap_cfg.get("ssl", True))
    timeout = float(imap_cfg.get("timeout_s", cfg.get("timeout_s", 20)))
    mailbox = str(imap_cfg.get("mailbox") or "INBOX")
    user = str(imap_cfg.get("user") or "")
    since_h = float(cfg.get("since_h", 24))
    limit = int(cfg.get("limit", 200))
    bcfg = cfg.get("bodies") or {}
    default_lane = cfg.get("unmapped_lane", base.STRICT_LANE)
    accounts = cfg.get("accounts") or {}
    factory = connect if connect is not None else connect_imap

    def body() -> base.Result:
        now_utc = to_utc(now)
        cutoff = now_utc - timedelta(hours=since_h)
        since_day = cutoff - timedelta(days=1)
        imap_since = f"{since_day.day:02d}-{_MONTHS[since_day.month - 1]}-{since_day.year}"

        client = factory(host, port, use_ssl, timeout)
        try:
            typ, _ = client.login(user, password)
            if typ != "OK":
                raise base.CollectorError("login_failed")
            typ, sel_data = client.select(mailbox, readonly=True)
            if typ != "OK":
                raise base.CollectorError("select_failed")
            uidvalidity = _extract_uidvalidity(client, sel_data)
            if limit <= 0:
                return base.Result([], base.coverage(SOURCE, True, None, 0))

            typ, search_data = client.uid("SEARCH", None, "OR", "UNSEEN", "FLAGGED", "SINCE", imap_since)
            if typ != "OK":
                raise base.CollectorError("search_failed")
            raw_uids = search_data[0] if search_data and search_data[0] else b""
            if isinstance(raw_uids, bytes):
                raw_uids = raw_uids.decode("ascii", errors="ignore")
            uids = [u for u in str(raw_uids).split() if u]
            uids.sort(key=lambda u: int(u) if u.isdigit() else 0, reverse=True)

            fetched = base.stamp(now)
            budget = {"left": int(bcfg.get("total_chars", 20000)), "n": 0}
            matched: list[tuple[datetime, int, dict]] = []

            for uid in uids:
                lane = base.resolve_lane([user], accounts, default_lane)
                if lane == base.IGNORE:
                    continue
                typ, msg_data = client.uid("FETCH", uid, "(FLAGS INTERNALDATE BODY.PEEK[])")
                if typ != "OK":
                    continue
                parts = _extract_fetch_parts(msg_data)
                if parts is None:
                    continue
                meta_bytes, raw_bytes = parts
                flags = {f.lower() for f in imaplib.ParseFlags(meta_bytes)}
                unread = b"\\seen" not in flags
                flagged = b"\\flagged" in flags
                if not (unread or flagged):
                    continue
                msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
                rec_dt = _received_dt(meta_bytes, msg)
                if rec_dt is None or rec_dt < cutoff:
                    continue

                from_hdr = _safe_header(msg, "From")
                _, address = email.utils.parseaddr(from_hdr)
                subject_hdr = _safe_header(msg, "Subject")
                list_id = _safe_header(msg, "List-Id")
                auto_sub = _safe_header(msg, "Auto-Submitted").strip().lower()
                precedence = _safe_header(msg, "Precedence").strip().lower()
                automated = bool(auto_sub and auto_sub != "no") or precedence in ("bulk", "list", "junk")
                role = mail.sender_role(address, list_id or None, automated)
                fields = mail._body_fields(lambda _id, _url, raw=raw_bytes: _emlx_wrap(raw), uid, "imap", budget, bcfg)
                asks = bool(mail._ASKS.search(subject_hdr)) or bool(fields["body"] and mail._ASKS.search(fields["body"][:500]))
                needs_reply = role == "person" and (flagged or asks or bool(mail._PREFIX.match(subject_hdr)))
                when = rec_dt.astimezone(TZ).isoformat(timespec="seconds")
                domain = address.rsplit("@", 1)[-1].casefold() if "@" in address else None
                rec = base.record(
                    lane, SOURCE, f"mail:imap:{uidvalidity}:{uid}", fetched,
                    account=base.clip(user, 80), sender_role=role, sender_domain=base.clip(domain, 80),
                    subject=base.clip(subject_hdr, 160), subject_hash=mail.subject_hash(subject_hdr),
                    received=when, unread=unread, flagged=flagged, needs_reply=needs_reply,
                    pointer_only=lane == "work", untrusted_content=True, **fields,
                )
                matched.append((rec_dt, int(uid) if uid.isdigit() else 0, rec))
                if len(matched) >= limit:
                    break
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                client.logout()
            except Exception:  # noqa: BLE001
                pass

        matched.sort(key=lambda item: (item[0], item[1]), reverse=True)
        records = [item[2] for item in matched]
        return base.Result(records, base.coverage(SOURCE, True, None, len(records)))

    return base.guarded(SOURCE, body)
