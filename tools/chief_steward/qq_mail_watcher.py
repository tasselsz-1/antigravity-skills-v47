#!/usr/bin/env python3
"""Strictly read-only QQ Mail IMAP watcher for Chief Steward (zero SMTP, zero mutate, zero secret storage)."""

from __future__ import annotations

import argparse
import datetime as dt
import email
from email import policy
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
import html
import imaplib
import json
import os
import pathlib
import re
import socket
import sys
from typing import Any, Callable

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.chief_steward.paths import StewardPaths, resolve_paths  # noqa: E402

ENV_MAIL_USER = "QQ_MAIL_USER"
ENV_MAIL_AUTH_CODE = "QQ_MAIL_IMAP_AUTH_CODE"

DEFAULT_CONFIG: dict[str, Any] = {
    "schema_version": "1.0",
    "default_user": "",
    "imap_host": "imap.qq.com",
    "imap_port": 993,
    "timeout_sec": 15,
    "lookback_days": 60,
    "max_messages": 50,
    "poll_interval_minutes": 15,
    "snippet_max_chars": 260,
    "categories": [
        {
            "id": "iqiyi",
            "label": "爱奇艺 / 少儿",
            "priority": 1,
            "senders": ["qiyi.com", "iqiyi.com", "kids_support"],
            "keywords": [
                "爱奇艺",
                "少儿",
                "下架",
                "示例少儿剧",
                "示例主角",
                "激励",
                "付费节目",
                "星河计划",
                "审核退回",
                "打回",
                "驳回",
                "专辑",
                "上线",
            ],
        },
        {
            "id": "platform",
            "label": "平台运营 / 结算",
            "priority": 2,
            "senders": [
                "douyin.com",
                "bytedance.com",
                "kuaishou.com",
                "bilibili.com",
                "youku.com",
                "mgtv.com",
            ],
            "keywords": [
                "抖音",
                "快手",
                "红果",
                "番茄",
                "B站",
                "结算",
                "分成",
                "收益",
                "提现",
                "版权",
                "示例账号",
                "示例系列",
                "示例历史剧",
                "示例悬疑剧",
                "示例动画",
            ],
        },
        {
            "id": "business",
            "label": "商务 / 合作",
            "priority": 3,
            "senders": [],
            "keywords": ["合作", "商单", "报价", "签约", "合同", "授权", "发票", "商务"],
        },
    ],
}

_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_UID_RE = re.compile(rb"UID\s+(\d+)", re.IGNORECASE)
_FLAGS_RE = re.compile(rb"FLAGS\s*\(([^)]*)\)", re.IGNORECASE)
_IMAP_MONTHS = ("", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _imap_since_date(lookback_days: int) -> str:
    cutoff = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))) - dt.timedelta(days=max(1, lookback_days))
    return f"{cutoff.day:02d}-{_IMAP_MONTHS[cutoff.month]}-{cutoff.year}"


def now_iso() -> str:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")


def mask_email(addr: str) -> str:
    addr = (addr or "").strip()
    if "@" not in addr:
        return ""
    local, domain = addr.split("@", 1)
    if len(local) <= 4:
        masked = local[:1] + "***"
    else:
        masked = local[:3] + "***" + local[-2:]
    return f"{masked}@{domain}"


def sanitize_secret(text: str, secret: str) -> str:
    if not text:
        return ""
    cleaned = str(text)
    if secret and len(secret) >= 4:
        cleaned = cleaned.replace(secret, "***REDACTED***")
    return cleaned


def _read_windows_user_env(name: str) -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
            return str(value).strip()
    except OSError:
        return ""


def get_credentials(
    config: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Read QQ Mail user and IMAP auth code strictly from env (never stored in files)."""
    source_env = env if env is not None else os.environ
    user = (source_env.get(ENV_MAIL_USER) or "").strip()
    auth = (source_env.get(ENV_MAIL_AUTH_CODE) or "").strip()
    if env is None:
        if not user:
            user = _read_windows_user_env(ENV_MAIL_USER)
        if not auth:
            auth = _read_windows_user_env(ENV_MAIL_AUTH_CODE)
    if not user and config:
        user = str(config.get("default_user") or "").strip()
    return user, auth


def ensure_config(paths: StewardPaths) -> dict[str, Any]:
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    if paths.mail_watch_config_json.exists():
        try:
            loaded = json.loads(paths.mail_watch_config_json.read_text(encoding="utf-8"))
            merged = dict(DEFAULT_CONFIG)
            merged.update(loaded)
            return merged
        except Exception:
            pass
    tmp = paths.mail_watch_config_json.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(paths.mail_watch_config_json)
    return dict(DEFAULT_CONFIG)


def _save_state(paths: StewardPaths, state: dict[str, Any]) -> None:
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    tmp = paths.mail_watch_state_json.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(paths.mail_watch_state_json)


def load_mail_state(paths: StewardPaths, env: dict[str, str] | None = None) -> dict[str, Any]:
    cfg = ensure_config(paths)
    user, auth = get_credentials(cfg, env=env)
    configured = bool(user and auth)
    base: dict[str, Any] = {
        "schema_version": "1.0",
        "configured": configured,
        "readonly_enforced": True,
        "account_masked": mask_email(user),
        "imap_host": cfg.get("imap_host", "imap.qq.com"),
        "poll_interval_minutes": int(cfg.get("poll_interval_minutes", 15)),
        "status": "ready_unchecked" if configured else "not_configured",
        "status_message": (
            "已检测到只读授权码，点击「立即巡检邮箱」开始拉取"
            if configured
            else "尚未配置本机环境变量 QQ_MAIL_IMAP_AUTH_CODE（双击桌面「配置QQ邮箱只读授权码」即可安全绑定，密钥绝不落盘或入对话）"
        ),
        "checked_at": "",
        "total_scanned": 0,
        "priority_count": 0,
        "new_priority_count": 0,
        "unread_priority_count": 0,
        "seen_uids": [],
        "priority_messages": [],
        "recent_messages": [],
    }
    if not paths.mail_watch_state_json.exists():
        return base
    try:
        saved = json.loads(paths.mail_watch_state_json.read_text(encoding="utf-8"))
    except Exception:
        return base
    merged = dict(base)
    merged.update(saved)
    merged["configured"] = configured
    merged["readonly_enforced"] = True
    merged["account_masked"] = mask_email(user) or merged.get("account_masked", "")
    merged["poll_interval_minutes"] = int(cfg.get("poll_interval_minutes", 15))
    if not configured:
        merged["status"] = "not_configured"
        merged["status_message"] = base["status_message"]
    elif merged.get("status") == "not_configured":
        merged["status"] = "ready_unchecked"
        merged["status_message"] = base["status_message"]
    return merged


def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(str(value)))).strip()
    except Exception:
        return str(value).strip()


def _decode_payload_bytes(raw: bytes, charset: str | None) -> str:
    tried: list[str] = []
    for cs in (charset, "utf-8", "gb18030", "gbk", "latin-1"):
        if not cs:
            continue
        low = cs.lower().strip()
        if low in tried:
            continue
        tried.append(low)
        try:
            return raw.decode(low, errors="replace")
        except LookupError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_snippet(msg: email.message.Message, max_chars: int = 260) -> str:
    plain_chunks: list[str] = []
    html_chunks: list[str] = []

    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        ctype = (part.get_content_type() or "").lower()
        disp = (part.get("Content-Disposition") or "").lower()
        if "attachment" in disp:
            continue
        if ctype not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        text = _decode_payload_bytes(payload, part.get_content_charset())
        if ctype == "text/plain":
            plain_chunks.append(text)
        else:
            html_chunks.append(text)

    if plain_chunks:
        raw_text = "\n".join(plain_chunks)
    elif html_chunks:
        raw_html = "\n".join(html_chunks)
        raw_html = _SCRIPT_STYLE_RE.sub(" ", raw_html)
        raw_text = html.unescape(_HTML_TAG_RE.sub(" ", raw_html))
    else:
        raw_text = ""

    cleaned = _WS_RE.sub(" ", raw_text).strip()
    if len(cleaned) > max_chars:
        return cleaned[: max_chars - 1].rstrip() + "…"
    return cleaned


def _parse_date_iso(raw_date: str | None) -> tuple[str, float]:
    if not raw_date:
        return "", 0.0
    try:
        parsed = parsedate_to_datetime(raw_date)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
        local_dt = parsed.astimezone(dt.timezone(dt.timedelta(hours=8)))
        return local_dt.strftime("%Y-%m-%d %H:%M"), local_dt.timestamp()
    except Exception:
        return str(raw_date)[:25], 0.0


def classify_message(
    sender_name: str,
    sender_addr: str,
    subject: str,
    snippet: str,
    categories: list[dict[str, Any]],
) -> dict[str, Any]:
    sender_low = f"{sender_name} {sender_addr}".lower()
    haystack_low = f"{sender_name} {sender_addr} {subject} {snippet}".lower()

    best: dict[str, Any] | None = None
    for cat in sorted(categories, key=lambda c: int(c.get("priority", 99))):
        matched_terms: list[str] = []
        for s_pat in cat.get("senders") or []:
            if s_pat and str(s_pat).lower() in sender_low:
                matched_terms.append(f"发件:{s_pat}")
        for kw in cat.get("keywords") or []:
            if kw and str(kw).lower() in haystack_low:
                matched_terms.append(str(kw))
        if matched_terms:
            best = {
                "is_priority": True,
                "category_id": str(cat.get("id", "priority")),
                "category_label": str(cat.get("label", "重点")),
                "priority_rank": int(cat.get("priority", 5)),
                "matched_rules": matched_terms[:4],
            }
            break

    if best:
        return best
    return {
        "is_priority": False,
        "category_id": "other",
        "category_label": "一般收件",
        "priority_rank": 99,
        "matched_rules": [],
    }


def _parse_fetch_response(
    fetch_data: list[Any],
    categories: list[dict[str, Any]],
    snippet_max_chars: int,
    fallback_uid: str,
) -> dict[str, Any] | None:
    meta_bytes = b""
    raw_msg_bytes = b""
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) >= 2:
            if isinstance(item[0], bytes):
                meta_bytes += b" " + item[0]
            if isinstance(item[1], bytes) and len(item[1]) > len(raw_msg_bytes):
                raw_msg_bytes = item[1]
        elif isinstance(item, bytes):
            meta_bytes += b" " + item

    if not raw_msg_bytes:
        return None

    uid_m = _UID_RE.search(meta_bytes)
    uid = uid_m.group(1).decode("ascii") if uid_m else str(fallback_uid)
    flags_m = _FLAGS_RE.search(meta_bytes)
    flags_raw = flags_m.group(1).decode("ascii", errors="ignore") if flags_m else ""
    unread = "\\Seen" not in flags_raw

    msg = email.message_from_bytes(raw_msg_bytes, policy=policy.default)
    raw_from = _decode_mime_header(msg.get("From"))
    sender_name, sender_addr = parseaddr(raw_from)
    sender_name = _decode_mime_header(sender_name) or sender_addr or raw_from
    subject = _decode_mime_header(msg.get("Subject")) or "(无主题)"
    date_display, date_ts = _parse_date_iso(msg.get("Date"))
    snippet = _extract_snippet(msg, max_chars=snippet_max_chars)
    cls = classify_message(sender_name, sender_addr, subject, snippet, categories)

    return {
        "uid": uid,
        "unread": unread,
        "from_name": sender_name[:60],
        "from_addr": sender_addr[:100],
        "subject": subject[:160],
        "date": date_display,
        "date_ts": date_ts,
        "snippet": snippet,
        **cls,
    }


def _default_imap_factory(host: str, port: int, timeout: int) -> imaplib.IMAP4_SSL:
    return imaplib.IMAP4_SSL(host, port, timeout=timeout)


def check_qq_mail(
    paths: StewardPaths,
    *,
    env: dict[str, str] | None = None,
    imap_factory: Callable[[str, int, int], Any] | None = None,
    mark_seen_in_state: bool = False,
) -> dict[str, Any]:
    """Perform a strictly read-only IMAP INBOX poll and save sanitized state JSON."""
    cfg = ensure_config(paths)
    prev_state = load_mail_state(paths, env=env)
    prev_seen = set(str(u) for u in (prev_state.get("seen_uids") or []))

    user, auth = get_credentials(cfg, env=env)
    checked_at = now_iso()

    if not user or not auth:
        state = {
            **prev_state,
            "configured": False,
            "readonly_enforced": True,
            "account_masked": mask_email(user),
            "status": "not_configured",
            "status_message": "尚未配置本机环境变量 QQ_MAIL_IMAP_AUTH_CODE（请运行本机脱敏配置脚本，密钥绝不落盘或入对话）",
            "checked_at": checked_at,
        }
        _save_state(paths, state)
        return state

    host = str(cfg.get("imap_host", "imap.qq.com"))
    port = int(cfg.get("imap_port", 993))
    timeout = int(cfg.get("timeout_sec", 15))
    lookback_days = max(7, min(int(cfg.get("lookback_days", 60)), 365))
    max_messages = max(5, min(int(cfg.get("max_messages", 50)), 100))
    snippet_max = int(cfg.get("snippet_max_chars", 260))
    categories = list(cfg.get("categories") or DEFAULT_CONFIG["categories"])

    factory = imap_factory or _default_imap_factory
    client = None
    try:
        client = factory(host, port, timeout)
        client.login(user, auth)
        # HARD READ-ONLY INVARIANT: never open INBOX writable!
        sel_status, _ = client.select("INBOX", readonly=True)
        if sel_status != "OK":
            raise RuntimeError(f"IMAP select INBOX readonly failed: {sel_status}")

        # QQ Mail may assign higher UIDs to backfilled historical messages, so search by SINCE window first.
        since_str = _imap_since_date(lookback_days)
        raw_uids: list[bytes] = []
        search_status, search_data = client.uid("search", None, "SINCE", since_str)
        if search_status == "OK" and search_data and search_data[0]:
            raw_uids = search_data[0].split()
        if not raw_uids:
            search_status, search_data = client.uid("search", None, "ALL")
            if search_status != "OK":
                raise RuntimeError(f"IMAP UID SEARCH failed: {search_status}")
            raw_uids = search_data[0].split() if (search_data and search_data[0]) else []

        raw_uids.sort(key=lambda b: int(b) if b.isdigit() else 0)
        target_uids = raw_uids[-max_messages:]
        target_uids.reverse()  # newest first

        parsed_all: list[dict[str, Any]] = []
        for uid_b in target_uids:
            uid_str = uid_b.decode("ascii", errors="ignore")
            if not uid_str:
                continue
            # Partial BODY.PEEK[]<0.32768> avoids downloading large attachments & preserves \Seen flags
            f_status, f_data = client.uid("fetch", uid_str, "(UID FLAGS BODY.PEEK[]<0.32768>)")
            if f_status != "OK" or not f_data:
                continue
            item = _parse_fetch_response(f_data, categories, snippet_max, uid_str)
            if item:
                item["is_new"] = item["uid"] not in prev_seen
                parsed_all.append(item)

        parsed_all.sort(key=lambda x: (x.get("date_ts", 0.0), int(x["uid"]) if x["uid"].isdigit() else 0), reverse=True)
        priority_msgs = [m for m in parsed_all if m["is_priority"]]
        new_priority = [m for m in priority_msgs if m["is_new"]]
        unread_priority = [m for m in priority_msgs if m["unread"]]

        updated_seen = list(prev_seen)
        if mark_seen_in_state or not prev_seen:
            for m in parsed_all:
                if m["uid"] not in prev_seen:
                    updated_seen.append(m["uid"])
            updated_seen = updated_seen[-500:]

        state = {
            "schema_version": "1.0",
            "configured": True,
            "readonly_enforced": True,
            "account_masked": mask_email(user),
            "imap_host": host,
            "poll_interval_minutes": int(cfg.get("poll_interval_minutes", 15)),
            "status": "ok",
            "status_message": (
                f"只读巡检成功：扫描最新 {len(parsed_all)} 封，命中重点 {len(priority_msgs)} 封（未读重点 {len(unread_priority)} 封，新增重点 {len(new_priority)} 封）"
            ),
            "checked_at": checked_at,
            "total_scanned": len(parsed_all),
            "priority_count": len(priority_msgs),
            "new_priority_count": len(new_priority),
            "unread_priority_count": len(unread_priority),
            "seen_uids": updated_seen,
            "priority_messages": priority_msgs[:25],
            "recent_messages": parsed_all[:25],
        }
        _save_state(paths, state)
        return state
    except imaplib.IMAP4.error as exc:
        err = sanitize_secret(str(exc), auth)
        state = {
            **prev_state,
            "configured": True,
            "readonly_enforced": True,
            "account_masked": mask_email(user),
            "status": "auth_error",
            "status_message": f"IMAP 登录或权限失败（请核对 16 位授权码而非 QQ 密码，且已开启 POP3/IMAP 服务）：{err[:180]}",
            "checked_at": checked_at,
        }
        _save_state(paths, state)
        return state
    except (OSError, socket.timeout, RuntimeError) as exc:
        err = sanitize_secret(str(exc), auth)
        state = {
            **prev_state,
            "configured": True,
            "readonly_enforced": True,
            "account_masked": mask_email(user),
            "status": "network_error",
            "status_message": f"邮箱只读巡检网络异常：{err[:180]}",
            "checked_at": checked_at,
        }
        _save_state(paths, state)
        return state
    finally:
        if client is not None:
            try:
                client.logout()
            except Exception:
                pass


def acknowledge_mail_alerts(paths: StewardPaths) -> dict[str, Any]:
    """Mark all currently cached message UIDs as seen in local watcher state (never touches IMAP server)."""
    state = load_mail_state(paths)
    seen = set(str(u) for u in (state.get("seen_uids") or []))
    for bucket in ("priority_messages", "recent_messages"):
        for m in state.get(bucket) or []:
            if m.get("uid"):
                seen.add(str(m["uid"]))
            m["is_new"] = False
    state["seen_uids"] = list(seen)[-500:]
    state["new_priority_count"] = 0
    _save_state(paths, state)
    return state


def format_mail_digest(state: dict[str, Any]) -> str:
    lines = [
        f"[QQ Mail Read-Only Watcher] status={state.get('status')} | account={state.get('account_masked') or 'N/A'} | checked={state.get('checked_at') or '-'}",
        f"Summary: {state.get('status_message', '')}",
    ]
    prio = state.get("priority_messages") or []
    if prio:
        lines.append("Priority messages:")
        for m in prio[:10]:
            badge = "[NEW]" if m.get("is_new") else ("[UNREAD]" if m.get("unread") else "[READ]")
            lines.append(
                f"  - {badge} [{m.get('category_label')}] {m.get('date')} | {m.get('from_name')} <{m.get('from_addr')}> | {m.get('subject')}"
            )
            if m.get("snippet"):
                lines.append(f"      {m['snippet'][:140]}")
    else:
        lines.append("Priority messages: (none)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Chief Steward strictly read-only QQ Mail IMAP watcher")
    parser.add_argument("--state-dir", default="")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_chk = sub.add_parser("check", help="Run a live read-only IMAP INBOX check")
    p_chk.add_argument("--json", dest="json_out", action="store_true")
    p_chk.add_argument("--mark-seen", action="store_true")

    p_st = sub.add_parser("status", help="Show cached mail watcher state without network call")
    p_st.add_argument("--json", dest="json_out", action="store_true")

    p_ack = sub.add_parser("ack", help="Mark cached alerts as acknowledged locally (does not modify IMAP)")
    p_ack.add_argument("--json", dest="json_out", action="store_true")

    args = parser.parse_args(argv)
    paths = resolve_paths(state_dir=args.state_dir or None)

    if args.cmd == "check":
        res = check_qq_mail(paths, mark_seen_in_state=args.mark_seen)
    elif args.cmd == "status":
        res = load_mail_state(paths)
    else:
        res = acknowledge_mail_alerts(paths)

    if getattr(args, "json_out", False):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_mail_digest(res))

    return 0 if res.get("status") in ("ok", "ready_unchecked", "not_configured") else 1


if __name__ == "__main__":
    raise SystemExit(main())
