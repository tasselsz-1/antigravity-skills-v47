"""Offline isolated unit tests for Chief Steward persistent web board and QQ Mail read-only IMAP watcher."""

from __future__ import annotations

from contextlib import redirect_stdout
from email.header import Header
from email.mime.text import MIMEText
import http.client
import imaplib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest

from tools.chief_steward import portfolio_scanner, qq_mail_watcher, steward_cli, web_board
from tools.chief_steward.paths import resolve_paths


def _make_mime(from_hdr: str, subject: str, body: str, date_hdr: str = "Thu, 24 Dec 2026 15:45:00 +0800") -> bytes:
    msg = MIMEText(body, "plain", "utf-8")
    msg["From"] = from_hdr
    msg["To"] = "1000000001@example.com"
    msg["Subject"] = str(Header(subject, "utf-8"))
    msg["Date"] = date_hdr
    return msg.as_bytes()


class _FakeImapClient:
    """In-memory IMAP stub verifying strict readonly=True and BODY.PEEK usage."""

    def __init__(self, messages: dict[str, tuple[str, bytes]], fail_login: bool = False) -> None:
        self.messages = messages
        self.fail_login = fail_login
        self.readonly_calls: list[bool] = []
        self.logged_out = False
        self.fetch_specs: list[str] = []
        self.search_calls: list[tuple[object, ...]] = []
        self.since_uids: list[str] | None = None

    def login(self, user: str, auth: str) -> tuple[str, list[bytes]]:
        if self.fail_login:
            raise imaplib.IMAP4.error(f"LOGIN failed for {user} with secret {auth}")
        return ("OK", [b"Logged in"])

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        self.readonly_calls.append(bool(readonly))
        if not readonly:
            raise AssertionError("IMAP select MUST enforce readonly=True")
        return ("OK", [str(len(self.messages)).encode("ascii")])

    def uid(self, command: str, *args: object) -> tuple[str, list[object]]:
        cmd = command.lower()
        if cmd == "search":
            self.search_calls.append(args)
            if len(args) >= 3 and str(args[1]).upper() == "SINCE" and self.since_uids is not None:
                uids = " ".join(self.since_uids).encode("ascii")
                return ("OK", [uids])
            uids = " ".join(self.messages.keys()).encode("ascii")
            return ("OK", [uids])
        if cmd == "fetch":
            uid_s = str(args[0])
            spec = str(args[1])
            self.fetch_specs.append(spec)
            if "BODY.PEEK" not in spec:
                raise AssertionError("Must use BODY.PEEK so unread flags are never mutated")
            flags, raw = self.messages[uid_s]
            header_meta = f"1 (UID {uid_s} FLAGS ({flags}) BODY[]<0> {{{len(raw)}}})".encode("ascii")
            return ("OK", [(header_meta, raw), b")"])
        raise AssertionError(f"Unexpected IMAP UID command: {command}")

    def logout(self) -> tuple[str, list[bytes]]:
        self.logged_out = True
        return ("BYE", [b"Logout"])


class TestWebBoardAndMail(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.state_dir = self.tmp_root / "state"
        self.brain_dir = self.tmp_root / "brain"
        self.media_dir = self.tmp_root / "media" / "babai_finals"
        self.media_dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, 5):
            (self.media_dir / f"ep0{i}.mp4").write_bytes(b"fake-mp4")

        self.paths = resolve_paths(state_dir=self.state_dir, brain_dir=self.brain_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.paths.projects_json.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "meta": {"steward_name": "TEST_BOARD", "north_star": "测试北极星"},
                    "projects": [{"id": "babai", "name": "示例历史剧", "status": "active"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.paths.portfolio_catalog_json.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "shows": [
                        {
                            "id": "babai",
                            "title": "《示例历史剧》",
                            "alias": "测试别名",
                            "priority": "P1",
                            "stage": "producing_launch",
                            "activeFocus": True,
                            "track": "历史复刻",
                            "totalEps": 108,
                            "doneEps": 2,
                            "onlineEps": 0,
                            "currentHeadline": "进展正常",
                            "blocker": "无",
                            "nextAction": "继续",
                            "funnel": {"script": 10, "storyboard": 6, "video": 4, "final": 2, "online": 0},
                            "paths": [str(self.media_dir)],
                            "windows": [],
                            "episodes": [],
                        }
                    ],
                    "triage": [
                        {
                            "id": "tri-1",
                            "group": "测试分组",
                            "showId": "babai",
                            "title": "测试待拍板",
                            "meta": "耗时 1 分钟",
                            "suggest": "立刻执行",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_qq_mail_readonly_classification_and_secret_redaction(self) -> None:
        secret = "abcdefghijklmnop"
        env = {"QQ_MAIL_USER": "1000000001@example.com", "QQ_MAIL_IMAP_AUTH_CODE": secret}

        msgs = {
            "101": (
                "",
                _make_mime(
                    "爱奇艺少儿 <kids@platform.example>",
                    "回复：申请下架《示例少儿科普剧》EP01",
                    "您好，已收到下架申请，预计今日内完成处理。",
                ),
            ),
            "102": (
                "\\Seen",
                _make_mime(
                    "Newsletter <promo@example.org>",
                    "周末促销通知",
                    "这是一封普通广告邮件。",
                ),
            ),
        }
        fake = _FakeImapClient(msgs)
        res = qq_mail_watcher.check_qq_mail(
            self.paths,
            env=env,
            imap_factory=lambda h, p, t: fake,
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(fake.readonly_calls, [True])
        self.assertTrue(fake.logged_out)
        self.assertEqual(res["total_scanned"], 2)
        self.assertEqual(res["priority_count"], 1)
        self.assertEqual(res["unread_priority_count"], 1)
        self.assertEqual(res["priority_messages"][0]["category_id"], "iqiyi")
        self.assertIn("下架申请", res["priority_messages"][0]["snippet"])
        self.assertEqual(res["account_masked"], "100***01@example.com")

        # State file must NEVER contain secret
        raw_state = self.paths.mail_watch_state_json.read_text(encoding="utf-8")
        self.assertNotIn(secret, raw_state)

        # Auth error must redact secret cleanly
        bad_fake = _FakeImapClient({}, fail_login=True)
        err_res = qq_mail_watcher.check_qq_mail(
            self.paths,
            env=env,
            imap_factory=lambda h, p, t: bad_fake,
        )
        self.assertEqual(err_res["status"], "auth_error")
        self.assertNotIn(secret, err_res["status_message"])
        self.assertIn("***REDACTED***", err_res["status_message"])

    def test_02_qq_mail_not_configured_graceful(self) -> None:
        res = qq_mail_watcher.check_qq_mail(self.paths, env={})
        self.assertEqual(res["status"], "not_configured")
        self.assertFalse(res["configured"])

    def test_03_scanner_live_probe_decisions_and_allowlist(self) -> None:
        custom_probes = (
            {
                "id": "test_babai",
                "show_id": "babai",
                "label": "测试MP4",
                "path": str(self.media_dir),
                "mode": "ext_count",
                "exts": (".mp4",),
                "sync_done_eps": True,
            },
        )
        snap = portfolio_scanner.scan_portfolio(self.paths, live_disk=True, probe_defs=custom_probes)
        self.assertEqual(snap["shows"][0]["doneEps"], 4)

        portfolio_scanner.save_decisions(
            self.paths,
            {
                "shows": {"babai": {"decision": "prioritize", "note": "先发抖音"}},
                "triage": {"tri-1": {"done": True, "note": "已拍板"}},
            },
        )
        snap2 = portfolio_scanner.scan_portfolio(self.paths, live_disk=False)
        self.assertEqual(snap2["shows"][0]["userDecision"], "prioritize")
        self.assertEqual(snap2["summary"]["triage_done"], 1)
        md = portfolio_scanner.render_decisions_markdown(snap2)
        self.assertIn("优先推进", md)
        self.assertIn("- [x] 测试待拍板", md)

        with self.assertRaises(ValueError):
            portfolio_scanner.save_decisions(self.paths, {"shows": {"babai": {"decision": "hack"}}})

        ok_in, _, _ = portfolio_scanner.is_allowed_open_path(str(self.media_dir), allowed_roots=(self.tmp_root,))
        self.assertTrue(ok_in)
        ok_out, _, _ = portfolio_scanner.is_allowed_open_path(str(Path.home()), allowed_roots=(self.media_dir,))
        self.assertFalse(ok_out)

    def test_04_web_board_http_routes_and_security(self) -> None:
        opened: list[Path] = []
        server = web_board.create_server(
            self.paths,
            host="127.0.0.1",
            port=0,
            live_disk=False,
            allowed_open_roots=(self.tmp_root,),
            open_handler=lambda p: opened.append(p),
            mail_checker=lambda p: {"status": "ok", "priority_count": 2, "new_priority_count": 1, "unread_priority_count": 1, "priority_messages": [], "recent_messages": []},
        )
        port = server.server_port
        t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)

            # 1. Index HTML
            conn.request("GET", "/")
            r = conn.getresponse()
            html = r.read().decode("utf-8")
            self.assertEqual(r.status, 200)
            self.assertIn("大管家 · 全剧常驻总控台", html)

            # 2. Health
            conn.request("GET", "/api/health")
            r = conn.getresponse()
            h = json.loads(r.read().decode("utf-8"))
            self.assertEqual(r.status, 200)
            self.assertEqual(h["service"], "chief-steward-board")

            # 3. Persist decision
            conn.request(
                "POST",
                "/api/decisions",
                body=json.dumps({"shows": {"babai": {"decision": "hold", "note": "先看反馈"}}}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
            )
            r = conn.getresponse()
            self.assertEqual(r.status, 200)
            r.read()

            # 4. Cross-origin CSRF blocked
            conn.request(
                "POST",
                "/api/decisions",
                body=b"{}",
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
            )
            r = conn.getresponse()
            self.assertEqual(r.status, 403)
            r.read()

            # 5. Open allowed path vs disallowed path
            conn.request(
                "POST",
                "/api/open-path",
                body=json.dumps({"path": str(self.media_dir)}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            r = conn.getresponse()
            self.assertEqual(r.status, 200)
            r.read()
            self.assertEqual(opened, [self.media_dir.resolve()])

            conn.request(
                "POST",
                "/api/open-path",
                body=json.dumps({"path": str(Path.cwd().anchor)}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            r = conn.getresponse()
            self.assertEqual(r.status, 403)
            r.read()

            # 6. Mail check route
            conn.request("POST", "/api/mail/check", body=b"{}", headers={"Content-Type": "application/json"})
            r = conn.getresponse()
            mres = json.loads(r.read().decode("utf-8"))
            self.assertEqual(r.status, 200)
            self.assertEqual(mres["mail"]["priority_count"], 2)

            # 7. Export markdown reflects persisted decision
            conn.request("GET", "/api/export-markdown")
            r = conn.getresponse()
            md_res = json.loads(r.read().decode("utf-8"))
            self.assertEqual(r.status, 200)
            self.assertIn("暂缓观察", md_res["markdown"])
            conn.close()
        finally:
            server.shutdown()
            server.server_close()
            t.join(timeout=3)

    def test_05_steward_cli_mail_check_subcommand(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = steward_cli.main(["--state-dir", str(self.state_dir), "mail-check", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertIn("readonly_enforced", parsed)
        self.assertTrue(parsed["readonly_enforced"])

    def test_06_qq_mail_uses_since_window_against_backfilled_uids(self) -> None:
        env = {"QQ_MAIL_USER": "1000000001@example.com", "QQ_MAIL_IMAP_AUTH_CODE": "abcdefghijklmnop"}
        msgs = {
            "797": (
                "\\Seen",
                _make_mime(
                    "平台审核员 <reviewer@platform.example>",
                    "RE: 关于账号无法创建少儿付费节目的问题",
                    "少儿付费权限已开通。",
                    date_hdr="Wed, 02 Dec 2026 09:52:05 +0800",
                ),
            ),
            "905": (
                "\\Seen",
                _make_mime(
                    "示例商店 <store@vendor.example>",
                    "针对 Microsoft 365 个人版的退款",
                    "已将费用退回支付宝。",
                    date_hdr="Fri, 08 Oct 2021 15:12:00 +0800",
                ),
            ),
        }
        fake = _FakeImapClient(msgs)
        fake.since_uids = ["797"]
        res = qq_mail_watcher.check_qq_mail(
            self.paths,
            env=env,
            imap_factory=lambda h, p, t: fake,
        )
        self.assertEqual(res["status"], "ok")
        self.assertTrue(any(len(c) >= 3 and str(c[1]).upper() == "SINCE" for c in fake.search_calls))
        self.assertEqual(res["total_scanned"], 1)
        self.assertEqual(res["priority_count"], 1)
        self.assertEqual(res["priority_messages"][0]["uid"], "797")


if __name__ == "__main__":
    unittest.main()
