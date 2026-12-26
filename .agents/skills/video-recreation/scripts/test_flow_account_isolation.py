#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Google Flow 多账号动态代理与状态隔离后端单测。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import flow_account_isolation as iso  # noqa: E402
import flow_image_runner  # noqa: E402
import flow_runner  # noqa: E402
import flow_traffic_guard as guard  # noqa: E402


def _write_sample_registry(tmp_dir: Path, *, strict: bool = True) -> Path:
    cfg = tmp_dir / "accounts.json"
    data = {
        "schema_version": 1,
        "enabled": True,
        "strict_unknown_profile": strict,
        "split_ledger_by_profile": True,
        "egress_check_urls": ["https://primary.test/ip", "https://fallback.test/ip"],
        "egress_timeout_sec": 5,
        "egress_cache_ttl_sec": 60,
        "accounts": {
            "acc_main": {
                "role": "main",
                "email": "main@example.com",
                "proxy": "http://127.0.0.1:17894",
                "expected_ip": "203.0.113.10",
                "ledger_path": str(tmp_dir / "ledger_main.json"),
                "lock_path": str(tmp_dir / "ledger_main.lock"),
                "isolate_db": False,
            },
            "acc_alt": {
                "role": "alt",
                "email": "alt@example.com",
                "proxy": "http://127.0.0.1:17892",
                "expected_ip": "198.51.100.20",
                "ledger_path": str(tmp_dir / "ledger_alt.json"),
                "lock_path": str(tmp_dir / "ledger_alt.lock"),
                "isolate_db": True,
                "db_path": str(tmp_dir / "gflow_acc_alt.db"),
            },
        },
    }
    cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg


class FlowAccountIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        iso.clear_egress_cache()

    def tearDown(self) -> None:
        iso.clear_egress_cache()

    def test_validate_proxy_rejects_credentials_and_bad_formats(self) -> None:
        self.assertEqual(iso.validate_proxy_url("http://127.0.0.1:17892"), "http://127.0.0.1:17892")
        self.assertEqual(iso.validate_proxy_url("socks5://127.0.0.1:17893"), "socks5://127.0.0.1:17893")
        with self.assertRaises(iso.AccountIsolationError):
            iso.validate_proxy_url("http://user:pass@127.0.0.1:17892")
        with self.assertRaises(iso.AccountIsolationError):
            iso.validate_proxy_url("http://127.0.0.1")
        with self.assertRaises(iso.AccountIsolationError):
            iso.validate_proxy_url("ftp://127.0.0.1:17892")

    def test_resolve_by_profile_and_role_alias(self) -> None:
        with TemporaryDirectory() as td:
            cfg = _write_sample_registry(Path(td))
            b1 = iso.resolve_account_binding("acc_alt", config_path=cfg, require_registered=True)
            assert b1 is not None
            self.assertEqual(b1.profile, "acc_alt")
            self.assertEqual(b1.proxy, "http://127.0.0.1:17892")
            self.assertEqual(b1.expected_ip, "198.51.100.20")

            b2 = iso.resolve_account_binding("alt", config_path=cfg, require_registered=True)
            assert b2 is not None
            self.assertEqual(b2.profile, "acc_alt")

    def test_prepare_isolated_env_injects_dual_proxy_and_never_mutates_parent(self) -> None:
        with TemporaryDirectory() as td:
            cfg = _write_sample_registry(Path(td))
            parent_base = {
                "HTTP_PROXY": "http://127.0.0.1:<PROXY_PORT>",
                "HTTPS_PROXY": "http://127.0.0.1:<PROXY_PORT>",
                "ALL_PROXY": "socks5://127.0.0.1:<PROXY_PORT>",
                "NO_PROXY": "internal.local",
            }
            with mock.patch.object(iso, "_probe_ip_via_proxy", return_value="198.51.100.20") as probe:
                env, meta = iso.prepare_isolated_env(
                    "acc_alt",
                    base_env=parent_base,
                    config_path=cfg,
                    verify_egress=True,
                )
            probe.assert_called_once()
            self.assertTrue(meta["isolated"])
            self.assertEqual(meta["verified_exit_ip"], "198.51.100.20")
            self.assertEqual(env["GFLOW_CLI_PROFILE"], "acc_alt")
            self.assertEqual(env["GFLOW_CLI_BROWSER_PROXY"], "http://127.0.0.1:17892")
            self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:17892")
            self.assertEqual(env["HTTP_PROXY"], "http://127.0.0.1:17892")
            self.assertNotIn("ALL_PROXY", env)
            self.assertIn("127.0.0.1", env["NO_PROXY"])
            self.assertIn("localhost", env["NO_PROXY"])
            self.assertIn("internal.local", env["NO_PROXY"])
            self.assertEqual(env["GFLOW_CLI_DB_PATH"], str(Path(td) / "gflow_acc_alt.db"))
            # 父环境字典未被污染
            self.assertEqual(parent_base["HTTP_PROXY"], "http://127.0.0.1:<PROXY_PORT>")

    def test_egress_mismatch_and_unknown_profile_fail_closed(self) -> None:
        with TemporaryDirectory() as td:
            cfg = _write_sample_registry(Path(td), strict=True)
            with mock.patch.object(iso, "_probe_ip_via_proxy", return_value="203.0.113.10"):
                with self.assertRaises(iso.AccountIsolationError) as ctx:
                    iso.prepare_isolated_env("acc_alt", base_env={}, config_path=cfg, verify_egress=True)
                self.assertIn("出口 IP 断言失败", str(ctx.exception))

            with self.assertRaises(iso.AccountIsolationError) as ctx2:
                iso.prepare_isolated_env("acc_unregistered", base_env={}, config_path=cfg, verify_egress=True)
            self.assertIn("未在动态隔离注册表", str(ctx2.exception))

    def test_browser_proxy_conflict_fails_closed(self) -> None:
        with TemporaryDirectory() as td:
            cfg = _write_sample_registry(Path(td))
            with self.assertRaises(iso.AccountIsolationError) as ctx:
                iso.prepare_isolated_env(
                    "acc_alt",
                    base_env={"GFLOW_CLI_BROWSER_PROXY": "http://127.0.0.1:17894"},
                    config_path=cfg,
                    verify_egress=False,
                )
            self.assertIn("代理冲突", str(ctx.exception))

    def test_egress_fallback_url_and_cache(self) -> None:
        with TemporaryDirectory() as td:
            cfg = _write_sample_registry(Path(td))
            calls: list[str] = []

            def fake_probe(proxy: str, url: str, timeout: float) -> str:
                calls.append(url)
                if "primary" in url:
                    raise TimeoutError("primary timed out")
                return "203.0.113.10"

            with mock.patch.object(iso, "_probe_ip_via_proxy", side_effect=fake_probe):
                ip1 = iso.verify_proxy_egress_ip(
                    "http://127.0.0.1:17894",
                    "203.0.113.10",
                    urls=("https://primary.test/ip", "https://fallback.test/ip"),
                    cache_ttl_sec=60.0,
                )
                ip2 = iso.verify_proxy_egress_ip(
                    "http://127.0.0.1:17894",
                    "203.0.113.10",
                    urls=("https://primary.test/ip", "https://fallback.test/ip"),
                    cache_ttl_sec=60.0,
                )
            self.assertEqual(ip1, "203.0.113.10")
            self.assertEqual(ip2, "203.0.113.10")
            self.assertEqual(calls, ["https://primary.test/ip", "https://fallback.test/ip"])
            self.assertTrue(cfg.is_file())

    def test_dynamic_register_and_remove_without_touching_code(self) -> None:
        with TemporaryDirectory() as td:
            cfg = _write_sample_registry(Path(td))
            binding, saved = iso.register_account(
                profile="acc_fourth",
                proxy="http://127.0.0.1:17895",
                expected_ip="1.2.3.4",
                role="fourth",
                email="fourth@example.com",
                config_path=cfg,
            )
            self.assertEqual(saved, cfg)
            self.assertEqual(binding.profile, "acc_fourth")
            self.assertEqual(binding.proxy, "http://127.0.0.1:17895")
            self.assertTrue(binding.ledger_path.name.endswith("acc_fourth.json"))

            removed, _ = iso.remove_account("acc_fourth", config_path=cfg)
            self.assertTrue(removed)
            self.assertIsNone(iso.resolve_account_binding("acc_fourth", config_path=cfg))

    def test_runner_governor_and_lock_split_by_profile_automatically(self) -> None:
        with TemporaryDirectory() as td:
            cfg = _write_sample_registry(Path(td))
            with mock.patch.dict(os.environ, {iso.ENV_ACCOUNTS_CONFIG: str(cfg)}, clear=False):
                alt_args = argparse.Namespace(profile="acc_alt", ledger_path="", lock_path="")
                gov_alt = flow_image_runner._get_governor(alt_args)
                self.assertEqual(gov_alt.ledger_path, Path(td) / "ledger_alt.json")
                self.assertEqual(flow_runner._flow_lock_path(alt_args, gov_alt), Path(td) / "ledger_alt.lock")

                # 显式 --ledger-path 永远优先
                custom_ledger = Path(td) / "custom.json"
                explicit_args = argparse.Namespace(profile="acc_alt", ledger_path=str(custom_ledger), lock_path="")
                gov_custom = flow_runner._get_governor(explicit_args)
                self.assertEqual(gov_custom.ledger_path, custom_ledger)
                self.assertEqual(flow_runner._flow_lock_path(explicit_args, gov_custom), Path(td) / "custom.lock")

    def test_flow_subprocess_env_integrates_isolation_and_config_off_disables(self) -> None:
        with TemporaryDirectory() as td:
            cfg = _write_sample_registry(Path(td))
            with mock.patch.dict(os.environ, {iso.ENV_ACCOUNTS_CONFIG: str(cfg)}, clear=False):
                with mock.patch.object(iso, "_probe_ip_via_proxy", return_value="198.51.100.20"):
                    env = guard.flow_subprocess_env(profile="acc_alt", verify_egress=True)
                self.assertEqual(env["GFLOW_CLI_BROWSER_PROXY"], "http://127.0.0.1:17892")
                self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:17892")
                self.assertEqual(env["GFLOW_CLI_TRANSPORT"], "ui_automation")

            with mock.patch.dict(os.environ, {iso.ENV_ACCOUNTS_CONFIG: "off"}, clear=False):
                self.assertIsNone(iso.find_accounts_config_path())
                env_off, meta_off = iso.prepare_isolated_env("acc_alt", base_env={}, verify_egress=True)
                self.assertFalse(meta_off["isolated"])
                self.assertNotIn("GFLOW_CLI_BROWSER_PROXY", env_off)

    def test_account_nurture_policy_tightens_only_target_and_auto_expires(self) -> None:
        with TemporaryDirectory() as td:
            cfg = Path(td) / "accounts.json"
            payload = {
                "schema_version": 1,
                "enabled": True,
                "strict_unknown_profile": True,
                "split_ledger_by_profile": True,
                "accounts": {
                    "acc_main": {
                        "role": "main",
                        "proxy": "http://127.0.0.1:17894",
                        "expected_ip": "203.0.113.10",
                        "ledger_path": str(Path(td) / "ledger_main.json"),
                    },
                    "acc_low": {
                        "role": "alt",
                        "proxy": "http://127.0.0.1:17892",
                        "expected_ip": "198.51.100.20",
                        "ledger_path": str(Path(td) / "ledger_low.json"),
                        "nurture": {
                            "enabled": True,
                            "until_iso": "2026-12-19T12:30:00+08:00",
                            "reason": "低分养号7天",
                            "policy_overrides": {
                                "image_s2s_gap_sec": 180.0,
                                "image_finish_floor_recovery_sec": 120.0,
                                "image_max_per_hour": 6,
                                "max_recaptcha_per_window": 3,
                                "max_chrome_launches_day": 2,
                                "waf_recovery_probe_count": 4,
                            },
                        },
                    },
                },
            }
            cfg.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            with mock.patch.dict(os.environ, {iso.ENV_ACCOUNTS_CONFIG: str(cfg)}, clear=False):
                # 养号期内（2026-12-13）：仅 acc_low 生效，acc_main 不受影响
                active_ts = 1797136200.0  # 2026-12-13T12:30:00+08:00
                gov_low = guard.TrafficGovernor(Path(td) / "ledger_low.json", profile="acc_low")
                s_low = gov_low.summarize_image(guard.TrafficPolicy(), current_ts=active_ts)
                self.assertTrue(s_low["nurture_active"])
                self.assertEqual(s_low["effective_s2s_gap_sec"], 180.0)
                self.assertEqual(s_low["effective_image_max_per_hour"], 6)
                self.assertEqual(s_low["effective_max_recaptcha_per_window"], 3)
                self.assertEqual(s_low["effective_max_chrome_launches_day"], 2)
                self.assertEqual(s_low["max_chrome_launches_24h_hard"], 2)
                self.assertEqual(s_low["chrome_launch_overnight_rest_sec"], 0.0)

                # 养号期 2 次冷启后仅休 2h28m 绝不触发大休清零，严格硬拒第 3 次冷启
                with mock.patch.object(guard, "now_ts", return_value=active_ts):
                    gov_low.save({
                        "events": [
                            {"ts": active_ts - 14000, "action": "chrome_launch", "chrome_launch": True,
                             "chrome_launch_id": "n-1", "session_mode": "daemon_init", "outcome": "OK", "exit_code": 0},
                            {"ts": active_ts - 10000, "action": "chrome_launch", "chrome_launch": True,
                             "chrome_launch_id": "n-2", "session_mode": "daemon_init", "outcome": "OK", "exit_code": 0},
                        ]
                    })
                    allowed_3rd, _, _ = gov_low.check_chrome_launch_allowed(guard.TrafficPolicy(), now=active_ts)
                self.assertFalse(allowed_3rd)

                gov_main = guard.TrafficGovernor(Path(td) / "ledger_main.json", profile="acc_main")
                s_main = gov_main.summarize_image(guard.TrafficPolicy(), current_ts=active_ts)
                self.assertFalse(s_main["nurture_active"])
                self.assertEqual(s_main["effective_s2s_gap_sec"], 60.0)
                self.assertEqual(s_main["effective_image_max_per_hour"], 24)

                # 超过 7 天到期日（2026-12-20）：自动恢复常规策略
                expired_ts = 1797741000.0  # 2026-12-20T12:30:00+08:00
                s_expired = gov_low.summarize_image(guard.TrafficPolicy(), current_ts=expired_ts)
                self.assertFalse(s_expired["nurture_active"])
                self.assertEqual(s_expired["effective_s2s_gap_sec"], 60.0)
                self.assertEqual(s_expired["effective_image_max_per_hour"], 24)

    def test_isolate_db_sets_both_env_vars_and_split_db_lossless(self) -> None:
        import contextlib
        import sqlite3

        with TemporaryDirectory() as td:
            root = Path(td)
            src_db = root / "gflow.db"
            conn = sqlite3.connect(str(src_db))
            conn.executescript("""
                CREATE TABLE schema_migrations (version INT, filename TEXT, checksum TEXT, applied_at TEXT);
                CREATE TABLE profiles (name TEXT, profile_dir TEXT, first_seen_at TEXT, last_used_at TEXT);
                CREATE TABLE projects (id TEXT, profile_name TEXT, flow_project_id TEXT, title TEXT);
                CREATE TABLE assets (id TEXT, profile_name TEXT, flow_project_id TEXT, flow_media_id TEXT, kind TEXT);
                CREATE TABLE operations (id TEXT, profile_name TEXT, flow_project_id TEXT, command TEXT);
                CREATE TABLE operation_assets (operation_id TEXT, asset_id TEXT, role TEXT, position INT);
                CREATE TABLE local_files (id TEXT, profile_name TEXT, asset_id TEXT, path TEXT, sha256 TEXT);
                INSERT INTO schema_migrations VALUES (1, '001.sql', 'abc', '2026-12-01');
                INSERT INTO profiles VALUES ('acc_a', '/a', 't1', 't2'), ('acc_b', '/b', 't1', 't2');
                INSERT INTO projects VALUES ('p1', 'acc_a', 'fp_a', 'PA'), ('p2', 'acc_b', 'fp_b', 'PB');
                INSERT INTO assets VALUES ('as1', 'acc_a', 'fp_a', 'mid_a1', 'image'), ('as2', 'acc_b', 'fp_b', 'mid_b1', 'image');
                INSERT INTO operations VALUES ('op1', 'acc_a', 'fp_a', 'video i2v'), ('op2', 'acc_b', 'fp_b', 'video i2v');
                INSERT INTO operation_assets VALUES ('op1', 'as1', 'input', 0), ('op2', 'as2', 'input', 0);
                INSERT INTO local_files VALUES ('lf1', 'acc_a', 'as1', '/tmp/a.png', 'sha_a'), ('lf2', 'acc_b', 'as2', '/tmp/b.png', 'sha_b');
            """)
            conn.commit()
            conn.close()

            cfg = root / "accounts.json"
            cfg.write_text(json.dumps({
                "schema_version": 1,
                "enabled": True,
                "strict_unknown_profile": True,
                "split_ledger_by_profile": True,
                "accounts": {
                    "acc_a": {
                        "role": "main",
                        "proxy": "http://127.0.0.1:17894",
                        "expected_ip": "203.0.113.10",
                        "ledger_path": str(root / "ledger_a.json"),
                        "lock_path": str(root / "ledger_a.lock"),
                        "isolate_db": False,
                    },
                    "acc_b": {
                        "role": "alt",
                        "proxy": "http://127.0.0.1:17892",
                        "expected_ip": "198.51.100.20",
                        "ledger_path": str(root / "ledger_b.json"),
                        "lock_path": str(root / "ledger_b.lock"),
                        "isolate_db": False,
                    },
                },
            }, indent=2), encoding="utf-8")

            # Active daemon must block --apply
            live_daemon = root / "gflow_video_daemon_acc_a.json"
            live_daemon.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
            with self.assertRaises(iso.AccountIsolationError):
                iso.split_shared_gflow_db(source_db=src_db, config_path=cfg, apply=True)
            live_daemon.unlink()

            # Dry-run previews cleanly
            preview = iso.split_shared_gflow_db(source_db=src_db, config_path=cfg, apply=False)
            self.assertTrue(preview["ok"])
            self.assertTrue(preview["dry_run"])
            self.assertEqual(len(preview["targets"]), 2)

            # Real lossless split + enable_config
            res = iso.split_shared_gflow_db(
                source_db=src_db, config_path=cfg, apply=True, enable_config=True
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["config_updated"])
            self.assertTrue(Path(res["backup_path"]).is_file())

            db_a = root / "gflow_acc_a.db"
            db_b = root / "gflow_acc_b.db"
            self.assertTrue(db_a.is_file())
            self.assertTrue(db_b.is_file())

            with contextlib.closing(sqlite3.connect(str(db_a))) as ca:
                self.assertEqual(ca.execute("SELECT name FROM profiles").fetchall(), [("acc_a",)])
                self.assertEqual(ca.execute("SELECT id FROM operations").fetchall(), [("op1",)])
                self.assertEqual(ca.execute("SELECT operation_id FROM operation_assets").fetchall(), [("op1",)])
            with contextlib.closing(sqlite3.connect(str(db_b))) as cb:
                self.assertEqual(cb.execute("SELECT name FROM profiles").fetchall(), [("acc_b",)])
                self.assertEqual(cb.execute("SELECT id FROM operations").fetchall(), [("op2",)])
                self.assertEqual(cb.execute("SELECT operation_id FROM operation_assets").fetchall(), [("op2",)])

            # After enable_config, prepare_isolated_env sets BOTH GFLOW_CLI_DB_PATH and GFLOW_DB_PATH
            with mock.patch.dict(os.environ, {iso.ENV_ACCOUNTS_CONFIG: str(cfg)}, clear=False):
                env_a, _ = iso.prepare_isolated_env("acc_a", base_env={}, verify_egress=False)
                self.assertEqual(Path(env_a["GFLOW_CLI_DB_PATH"]), db_a)
                self.assertEqual(Path(env_a["GFLOW_DB_PATH"]), db_a)
                self.assertEqual(iso.resolve_profile_db_path("acc_a", config_path=cfg), db_a)

                # _resolve_readonly_gflow_db respects GFLOW_CLI_DB_PATH
                with mock.patch.dict(os.environ, {"GFLOW_CLI_DB_PATH": str(db_b)}, clear=False):
                    self.assertEqual(guard._resolve_readonly_gflow_db(), db_b.resolve())

    def test_global_dispatch_lock_waits_reclaims_and_prevents_simultaneous_dispatch(self) -> None:
        import threading
        import time

        with TemporaryDirectory() as td:
            root = Path(td)
            lock_a = root / "ledger_a.lock"
            lock_b = root / "ledger_b.lock"
            g_a = guard.resolve_global_dispatch_lock_path(lock_a)
            g_b = guard.resolve_global_dispatch_lock_path(lock_b)
            self.assertIsNotNone(g_a)
            self.assertEqual(g_a, g_b)

            # Stale dead-PID lock is cleanly reclaimed
            assert g_a is not None
            g_a.write_text(json.dumps({"pid": 99999999, "profile": "dead_acc", "ts": 1.0}), encoding="utf-8")
            with guard.GlobalDispatchLock(g_a, profile="acc_a", action="i2v", job_id="seg_01", poll_min_sec=0.02, poll_max_sec=0.04):
                info = guard.inspect_global_dispatch_lock(g_a)
                self.assertTrue(info["locked"])
                self.assertEqual(info["profile"], "acc_a")
                self.assertEqual(info["job_id"], "seg_01")
                # Same-PID re-entry refuses immediately rather than deadlocking
                with self.assertRaises(RuntimeError):
                    guard.GlobalDispatchLock(g_a, profile="acc_a", wait_timeout_sec=1.0).acquire()
            self.assertFalse(guard.inspect_global_dispatch_lock(g_a)["locked"])

            # Cross-account waiter waits politely until holder finishes & releases before cooldown
            g_a.write_text(
                json.dumps({"pid": os.getppid(), "profile": "acc_a", "action": "i2v", "job_id": "seg_01", "ts": time.time()}),
                encoding="utf-8",
            )
            def _release_soon() -> None:
                time.sleep(0.18)
                g_a.unlink(missing_ok=True)

            t = threading.Thread(target=_release_soon, daemon=True)
            t.start()
            with guard.GlobalDispatchLock(g_a, profile="acc_b", action="i2v", job_id="seg_29", wait_timeout_sec=5.0, poll_min_sec=0.03, poll_max_sec=0.05) as lk:
                self.assertGreaterEqual(lk.waited_sec, 0.1)
                self.assertEqual(guard.inspect_global_dispatch_lock(g_a)["profile"], "acc_b")
            t.join(timeout=2.0)




    def test_two_hour_continuous_run_big_rest_video_and_image(self) -> None:
        import tempfile
        import flow_traffic_guard as ftg

        with tempfile.TemporaryDirectory() as td:
            # 1) Video: 5 slow clips spread across 2h 05m (never >=35m gap) -> triggers 2h continuous rest even though < 12 submits
            v_ledger = Path(td) / "v_cont_ledger.json"
            v_gov = ftg.TrafficGovernor(v_ledger)
            t0 = 1_800_000_000.0
            v_events = [
                {"ts": t0 - 7500.0, "action": "chrome_launch", "outcome": "OK", "request_sent": False, "submit_tokens": 0},
                {"ts": t0 - 7300.0, "action": "i2v", "outcome": "OK", "request_sent": True, "submit_tokens": 1, "recaptcha_tokens": 1},
                {"ts": t0 - 5500.0, "action": "i2v", "outcome": "OK", "request_sent": True, "submit_tokens": 1, "recaptcha_tokens": 1},
                {"ts": t0 - 3700.0, "action": "i2v", "outcome": "OK", "request_sent": True, "submit_tokens": 1, "recaptcha_tokens": 1},
                {"ts": t0 - 1900.0, "action": "i2v", "outcome": "OK", "request_sent": True, "submit_tokens": 1, "recaptcha_tokens": 1},
                {"ts": t0 - 120.0, "action": "i2v", "outcome": "OK", "request_sent": True, "submit_tokens": 1, "recaptcha_tokens": 1},
            ]
            v_gov.save({"version": 2, "breaker": {}, "events": v_events})
            v_pol = ftg.TrafficPolicy()
            sv = v_gov.summarize(v_pol, current_ts=t0)
            self.assertTrue(sv["video_heat_rest_due"])
            self.assertGreaterEqual(sv["video_continuous_run_sec"], 7200.0)
            self.assertEqual(sv["video_continuous_run_max_sec"], 7200.0)
            self.assertTrue(any("连续运行=" in r for r in sv["video_heat_rest_reasons"]))
            self.assertGreater(sv["video_heat_rest_remaining_sec"], 1900.0)

            # Natural silence >= 35m resets continuous run to 0 -> no false trigger
            sv_rested = v_gov.summarize(v_pol, current_ts=t0 + 2100.0)
            self.assertFalse(sv_rested["video_heat_rest_due"])
            self.assertEqual(sv_rested["video_continuous_run_sec"], 0.0)

            # Explicit record_heat_rest resets immediately
            v_gov.record_heat_rest(current_ts=t0)
            sv_rec = v_gov.summarize(v_pol, current_ts=t0 + 5.0)
            self.assertFalse(sv_rec["video_heat_rest_due"])
            self.assertEqual(sv_rec["video_continuous_run_sec"], 0.0)

            # 2) Image: continuous run >= 2h (without >=20m gap) triggers heat_rest_due even when image_daily_heat_rest_every=0
            i_ledger = Path(td) / "i_cont_ledger.json"
            i_gov = ftg.TrafficGovernor(i_ledger)
            i_events = [
                {"ts": t0 - 7300.0 + k * 900.0, "action": "image_t2i", "outcome": "OK", "request_sent": True, "submit_tokens": 1, "recaptcha_tokens": 1, "model": "nano3", "quota_pool": "nano3_shared", "quota_units": 4}
                for k in range(9)
            ]
            i_gov.save({"version": 2, "breaker": {}, "model_breakers": {}, "events": i_events})
            si = i_gov.summarize_image(v_pol, current_ts=t0)
            self.assertTrue(si["heat_rest_due"])
            self.assertGreaterEqual(si["image_continuous_run_sec"], 7200.0)
            self.assertTrue(any("连续运行=" in r for r in si["image_heat_rest_reasons"]))

            # Natural 20m gap resets image continuous run
            si_rested = i_gov.summarize_image(v_pol, current_ts=t0 + 1300.0)
            self.assertFalse(si_rested["heat_rest_due"])
            self.assertEqual(si_rested["image_continuous_run_sec"], 0.0)



if __name__ == "__main__":
    unittest.main()
