#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Google Flow 0 积分 1x 自动化生图系统完整单元测试与端到端集成测试
覆盖：
1. flow_traffic_guard.py: SingleFlightLock、退出码分类矩阵、视频/图像双域分治、单模型池隔离、WAF 恢复降速、高峰期判定
2. flow_image_adapters.py & flow_image_qc.py: 三套适配器、静态校验、Stage 2A Same Image Bug、接触表与 1K vs 4K 对比图
3. flow_image_runner.py: plan -> dry-run -> run -> 断点跳过、MODEL_QUOTA_EXCEEDED 分级、Same Image 拦截、WAF 403 熔断与解锁、qc-prep 补绘上限、4K 放大及向后兼容回归
"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import flow_image_adapters as adapters
import flow_image_qc as qc
import flow_image_runner as runner
import flow_runner as video_runner
import flow_traffic_guard as guard


def _make_pattern_png(path: Path, variant: str = "a", size: tuple[int, int] = (256, 256)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, (240, 240, 240) if variant == "a" else (20, 24, 30))
    draw = ImageDraw.Draw(im)
    if variant == "a":
        draw.rectangle([16, 16, 120, 120], fill=(220, 40, 40))
        draw.ellipse([130, 130, 235, 235], fill=(30, 90, 210))
        draw.line([(0, 255), (255, 0)], fill=(20, 160, 60), width=8)
    elif variant == "b":
        draw.polygon([(128, 16), (240, 230), (16, 230)], fill=(250, 200, 30))
        draw.rectangle([80, 100, 176, 196], fill=(170, 40, 200))
    elif variant == "c":
        for y in range(0, size[1], 32):
            draw.rectangle([0, y, size[0], y + 14], fill=(40, 180, 160))
    else:
        draw.ellipse([32, 32, 224, 224], fill=(255, 120, 40))
    im.save(path, format="PNG")
    return path


def _write_mock_gflow(tmp_dir: Path) -> tuple[Path, Path, Path]:
    """在临时目录生成跨平台 mock gflow 可执行包装器（Windows 为 .cmd）与配置文件。"""
    cfg_path = tmp_dir / "mock_gflow_config.json"
    log_path = tmp_dir / "mock_gflow_calls.jsonl"
    py_path = tmp_dir / "mock_gflow.py"
    cfg_path.write_text(json.dumps({"mode": "ok"}, ensure_ascii=False), encoding="utf-8")

    mock_src = r'''#!/usr/bin/env python3
import json
import os
import shutil
import sys
from pathlib import Path
from PIL import Image, ImageDraw

cfg_path = Path(os.environ["MOCK_GFLOW_CFG"])
log_path = Path(os.environ["MOCK_GFLOW_LOG"])
cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
argv = sys.argv[1:]

with log_path.open("a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": argv}, ensure_ascii=False) + "\n")

def _arg_val(flag: str, default: str = "") -> str:
    if flag in argv:
        idx = argv.index(flag)
        if idx + 1 < len(argv):
            return argv[idx + 1]
    return default

def _make_img(out_p: Path, w: int, h: int, color: tuple[int, int, int], fmt: str = "png") -> None:
    out_p.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (w, h), color)
    d = ImageDraw.Draw(im)
    d.rectangle([w // 8, h // 8, w // 2, h // 2], fill=(255 - color[0], 90, 40))
    d.ellipse([w // 3, h // 3, w - w // 8, h - h // 8], fill=(40, 180, 220))
    if str(fmt).lower() in ("jpg", "jpeg"):
        im.save(out_p, format="JPEG", quality=92)
    else:
        im.save(out_p, format="PNG")

if argv[:2] == ["image", "upscale"]:
    assert "--json" in argv and _arg_val("--transport") == "ui_automation"
    out_dir = Path(_arg_val("--out"))
    scale = _arg_val("--scale", "4k")
    media_id = argv[2]
    size = (384, 384) if scale == "4k" else (256, 256)
    output = out_dir / "images" / "2026-12-01" / f"{media_id}_{scale}.png"
    _make_img(output, size[0], size[1], (30, 60, 110))
    print(json.dumps({"status": "ok", "path": str(output), "media_id": media_id,
                      "project_id": _arg_val("--project"), "scale": scale}))
    raise SystemExit(0)

if len(argv) >= 2 and argv[0] == "image" and argv[1] in ("t2i", "i2i"):
    model = _arg_val("--model", "nano2")
    out_file = Path(_arg_val("--out-file"))
    cnt = max(1, int(_arg_val("-n", "1")))
    rules = cfg.get("by_model") or {}
    rule = rules.get(model) or cfg

    mode = rule.get("mode", "ok")
    if mode == "model_quota":
        sys.stderr.write(rule.get("stderr", "daily quota exceeded for model"))
        raise SystemExit(int(rule.get("exit_code", 4)))
    if mode == "waf_403":
        sys.stderr.write(rule.get("stderr", "WafRejectionError HTTP 403 unusual activity"))
        raise SystemExit(int(rule.get("exit_code", 10)))
    if mode == "hard_error":
        sys.stderr.write(rule.get("stderr", "ProfileLockedError: profile directory is in use"))
        raise SystemExit(int(rule.get("exit_code", 11)))

    req_pid = _arg_val("--project")
    req_pname = _arg_val("--project-name")
    if req_pid:
        proj_id = req_pid
    elif rule.get("project_id_from_name") and req_pname:
        proj_id = f"proj_{req_pname}"
    else:
        proj_id = rule.get("project_id", "proj_mock_001")

    img_fmt = str(rule.get("format", "png")).lower()
    cand_ext = ".jpg" if img_fmt in ("jpg", "jpeg") else out_file.suffix
    media_id = rule.get("media_id", f"media_{out_file.stem}")
    images = []
    if cnt == 1:
        actual_out = out_file.with_suffix(cand_ext) if img_fmt in ("jpg", "jpeg") else out_file
        if mode == "same_image":
            ref_copy = _arg_val("--ref") or rule.get("copy_from", "")
            actual_out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ref_copy, actual_out)
        else:
            color = (245, 220, 180) if model == "nano2" else (180, 220, 245)
            _make_img(actual_out, 256, 256, color, fmt=img_fmt)
        images.append({"media_name": media_id, "local_path": str(actual_out), "seed": 101})
    else:
        base_color = (245, 220, 180) if model == "nano2" else (180, 220, 245)
        bad_indices = set(int(x) for x in (rule.get("bad_indices") or []))
        for i in range(1, cnt + 1):
            cand_file = out_file.with_name(f"{out_file.stem}_{i}{cand_ext}")
            if mode == "same_image" or (mode == "partial_same_image" and i in bad_indices):
                ref_copy = _arg_val("--ref") or rule.get("copy_from", "")
                cand_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ref_copy, cand_file)
            else:
                c_color = (
                    max(0, base_color[0] - i * 25),
                    min(255, base_color[1] + i * 8),
                    min(255, base_color[2] + i * 12),
                )
                _make_img(cand_file, 256, 256, c_color, fmt=img_fmt)
            images.append({"media_name": f"{media_id}_{i}", "local_path": str(cand_file), "seed": 100 + i})

    sys.stdout.write(json.dumps({
        "status": "ok",
        "project_id": proj_id,
        "images": images,
    }, ensure_ascii=False) + "\n")
    raise SystemExit(0)

sys.stderr.write(f"Unhandled mock argv: {argv}\n")
raise SystemExit(1)
'''
    py_path.write_text(mock_src, encoding="utf-8")

    if os.name == "nt":
        bin_path = tmp_dir / "mock_gflow.cmd"
        bin_path.write_text(
            f'@echo off\r\nset "MOCK_GFLOW_CFG={cfg_path}"\r\nset "MOCK_GFLOW_LOG={log_path}"\r\n"{sys.executable}" "{py_path}" %*\r\n',
            encoding="utf-8",
        )
    else:
        bin_path = tmp_dir / "mock_gflow.sh"
        bin_path.write_text(
            f'#!/usr/bin/env sh\nMOCK_GFLOW_CFG="{cfg_path}" MOCK_GFLOW_LOG="{log_path}" "{sys.executable}" "{py_path}" "$@"\n',
            encoding="utf-8",
        )
        os.chmod(bin_path, 0o755)
    return bin_path, cfg_path, log_path


def _read_mock_calls(log_path: Path) -> list[list[str]]:
    if not log_path.is_file():
        return []
    return [json.loads(line)["argv"] for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    buf_out = io.StringIO()
    buf_err = io.StringIO()
    with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        rc = runner.main(argv)
    return rc, buf_out.getvalue(), buf_err.getvalue()


class TestTrafficGuardAndLock(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ledger = self.root / "ledger.json"
        self.lock = self.root / "flow.lock"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_single_flight_lock_reentrant_and_release(self) -> None:
        with guard.SingleFlightLock(self.lock):
            self.assertTrue(self.lock.is_file())
            with self.assertRaises(RuntimeError):
                with guard.SingleFlightLock(self.lock):
                    pass
        self.assertFalse(self.lock.exists())
        # 退出上下文后可再次获取
        with guard.SingleFlightLock(self.lock):
            self.assertTrue(self.lock.is_file())
        self.assertFalse(self.lock.exists())

    def test_failure_classification_matrices(self) -> None:
        # classify_gflow_image_failure 矩阵
        for rc in (4, 40):
            cat, _, exit_code = guard.classify_gflow_image_failure(rc, "", "requesting generations too quickly")
            self.assertEqual(cat, "RATE_LIMIT")
            self.assertEqual(exit_code, guard.EXIT_TRAFFIC_CAP)

        for rc, msg in (
            (4, "PER_MODEL_DAILY_QUOTA_REACHED"),
            (40, "You have reached the daily limit for Nano Banana Pro"),
            (4, "daily quota exceeded"),
        ):
            cat, _, exit_code = guard.classify_gflow_image_failure(rc, "", msg)
            self.assertEqual(cat, "MODEL_QUOTA_EXCEEDED", msg=f"rc={rc}, msg={msg}")
            self.assertEqual(exit_code, guard.EXIT_MODEL_QUOTA, msg=f"rc={rc}, msg={msg}")

        for rc in (5, 41):
            cat, _, exit_code = guard.classify_gflow_image_failure(rc, "", "policy violation")
            self.assertEqual(cat, "CONTENT_POLICY")
            self.assertEqual(exit_code, guard.EXIT_CONTENT_POLICY)

        cat, _, exit_code = guard.classify_gflow_image_failure(10, "", "")
        self.assertEqual(cat, "WAF_403")
        self.assertEqual(exit_code, guard.EXIT_AUTH_OR_CAPTCHA)

        for rc in (3, 8, 12, 14, 38):
            cat, _, exit_code = guard.classify_gflow_image_failure(rc, "", "")
            self.assertEqual(cat, "AUTH_LOCK")
            self.assertEqual(exit_code, guard.EXIT_AUTH_OR_CAPTCHA)

        for rc in (11, 22, 27, 28):
            cat, _, exit_code = guard.classify_gflow_image_failure(rc, "", "")
            self.assertEqual(cat, "HARD_BLOCK")
            self.assertEqual(exit_code, guard.EXIT_HARD_BLOCK)

        for rc in (37, 45):
            cat, _, exit_code = guard.classify_gflow_image_failure(rc, "", "")
            self.assertEqual(cat, "CREDIT_GUARD_ABORT")
            self.assertEqual(exit_code, guard.EXIT_CREDIT_GUARD)

        cat21, _, exit21 = guard.classify_gflow_image_failure(21, "", "invalid argument")
        self.assertEqual(cat21, "OTHER_ERROR")
        self.assertNotEqual(cat21, "RATE_LIMIT")
        self.assertEqual(exit21, 21)

        # classify_gflow_failure 视频向后兼容矩阵
        for rc in (4, 40):
            cat, _ = guard.classify_gflow_failure(rc, "", "")
            self.assertEqual(cat, "RATE_LIMIT_OR_QUOTA")
        for rc in (3, 8, 10, 12, 14, 38):
            cat, _ = guard.classify_gflow_failure(rc, "", "")
            self.assertEqual(cat, "AUTH_OR_CAPTCHA")
        for rc in (37, 45):
            cat, _ = guard.classify_gflow_failure(rc, "", "")
            self.assertEqual(cat, "CREDIT_GUARD_ABORT")
        vcat21, _ = guard.classify_gflow_failure(21, "", "invalid argument")
        self.assertEqual(vcat21, "OTHER_ERROR")

    def test_dual_domain_isolation_and_shared_last_ts(self) -> None:
        gov = guard.TrafficGovernor(self.ledger)
        policy = guard.TrafficPolicy()

        for i in range(3):
            gov.record_event("image_t2i", "ep01", f"img_{i}", 0.0, "OK", model="nano2", quota_pool="nano2_shared")
        v_sum = gov.summarize(policy)
        self.assertEqual(v_sum["hour_count"], 0)
        self.assertEqual(v_sum["day_count"], 0)
        self.assertEqual(v_sum["day_credits"], 0.0)

        i_sum_after_img = gov.summarize_image(policy)
        self.assertEqual(i_sum_after_img["pools"]["nano2_shared"]["used"], 3)

        # 记录 1 次视频 t2v 后，summarize_image() 仍返回 min_gap_wait_sec > 0（共享 last_ts）
        gov2 = guard.TrafficGovernor(self.root / "ledger_v.json")
        gov2.record_event("t2v", "ep01", "seg_01", 20.0, "OK", model="omni-1.2-flash")
        i_sum = gov2.summarize_image(policy)
        self.assertGreater(i_sum["min_gap_wait_sec"], 0.0)

    def test_all_modal_counts_and_bidirectional_cooldown(self) -> None:
        from unittest.mock import patch

        now = guard.now_ts()
        gov = guard.TrafficGovernor(self.ledger)
        policy = guard.TrafficPolicy(min_gap_sec=0, image_min_gap_sec=0)
        with patch.object(guard, "now_ts", return_value=now):
            gov.record_event("image_t2i", "ep", "a", 0, "OK", quota_units=4, chrome_launch=False)
            gov.record_event("image_upscale", "ep", "b", 0, "OK", chrome_launch=False)
        with patch.object(guard, "now_ts", return_value=now + 10):
            gov.record_event("video_i2v", "ep", "v", 0, "FAILED", request_sent=False, chrome_launch=False)
        allowed, wait, reason, code = gov.check_pre_submit(0, 0, policy, current_ts=now + 360, action="upscale")
        self.assertEqual((allowed, wait, code), (False, 540, guard.EXIT_TRAFFIC_CAP))
        self.assertIn("图片转视频", reason)
        self.assertTrue(gov.check_pre_submit(0, 0, policy, current_ts=now + 900, action="t2v")[0])

        with patch.object(guard, "now_ts", return_value=now + 901):
            gov.record_event("video_extend", "ep", "v", 0, "OK", chrome_launch=False)
            gov.record_event("character", "ep", "c", 0, "OK", chrome_launch=False)
        for summary in (gov.summarize(policy, now + 902), gov.summarize_image(policy, now + 902)):
            self.assertEqual(summary["all_modal_day_count"], 3)
            self.assertEqual(summary["all_modal_hour_count"], 3)
            self.assertEqual((summary["image_day_count"], summary["video_day_count"]), (2, 1))
            self.assertEqual((summary["last_image_ts"], summary["last_video_ts"]), (now, now + 901))
        allowed, wait, reason, code, _ = gov.check_image_pre_submit("image_upscale", "upscale", policy, scale="4k", current_ts=now + 1000)
        self.assertEqual((allowed, wait, code), (False, 801, guard.EXIT_TRAFFIC_CAP))
        self.assertIn("视频转图片", reason)

        data = gov.load()
        data["last_waf_ts"] = now + 800
        gov.save(data)
        summary = gov.summarize_image(policy, now + 1000)
        self.assertEqual(summary["effective_cross_modal_cooldown_sec"], 1800)
        self.assertEqual(summary["cross_modal_cooldown_remaining_sec"], 1701)
        self.assertEqual(gov.summarize_image(guard.TrafficPolicy(cross_modal_cooldown_sec=0), now + 1000)["cross_modal_cooldown_remaining_sec"], 0)

    def test_chrome_sliding_windows_and_launch_id_deduplication(self) -> None:
        from unittest.mock import patch

        now = guard.now_ts()
        gov = guard.TrafficGovernor(self.ledger)
        with patch.object(guard, "now_ts", return_value=now - 1000):
            gov.record_chrome_launch("a", "daemon_init")
        with patch.object(guard, "now_ts", return_value=now - 100):
            gov.record_chrome_launch("b", "daemon_init")
        with patch.object(guard, "now_ts", return_value=now - 10):
            gov.record_event("t2v", "ep", "v", 0, "OK", chrome_launch=True, chrome_launch_id="b")
            gov.record_event("image_t2i", "ep", "i", 0, "OK", chrome_launch=False, session_mode="daemon_reused")
        self.assertTrue(gov.check_chrome_launch_allowed(guard.TrafficPolicy(), now)[0])
        allowed, reason, wait = gov.check_chrome_launch_allowed(guard.TrafficPolicy(max_chrome_launches_day=2), now)
        self.assertFalse(allowed)
        self.assertEqual(wait, 85400)
        self.assertIn("共享 daemon", reason)
        self.assertTrue(gov.check_chrome_launch_allowed(guard.TrafficPolicy(max_chrome_launches_day=2), now + 85400)[0])

        data = gov.load()
        data["last_waf_ts"] = now - 300
        gov.save(data)
        summary = gov.summarize_image(guard.TrafficPolicy(), now)
        self.assertEqual((summary["chrome_launches_15m"], summary["chrome_launches_day"]), (1, 2))
        self.assertEqual((summary["effective_max_chrome_launches_15m"], summary["effective_max_chrome_launches_day"]), (1, 8))
        self.assertEqual(gov.check_chrome_launch_allowed(guard.TrafficPolicy(), now)[2], 800)
        self.assertTrue(gov.check_chrome_launch_allowed(
            guard.TrafficPolicy(max_chrome_launches_15m=0, max_chrome_launches_day=0), now,
        )[0])

    def test_recovery_launch_budget_is_local_to_window(self):
        gov = guard.TrafficGovernor(self.ledger)
        start = guard.now_ts() - 5000
        policy = guard.TrafficPolicy()
        def launch(ts):
            with patch.object(guard, "now_ts", return_value=ts):
                gov.record_chrome_launch(str(ts), "daemon_init")
        for delta in (-5000, -4000, -3000, -2000):
            launch(start + delta)
        data = gov.load()
        data["last_waf_ts"] = start
        gov.save(data)
        for delta in (1, 901):
            self.assertTrue(gov.check_chrome_launch_allowed(policy, start + delta)[0])
            launch(start + delta)
        # 尚未通过探针/双达标毕业前，恢复窗冷启限额持续拦截（绝不因死时钟静默跳过）
        for delta in (1801, 3599):
            for summarize in (gov.summarize, gov.summarize_image):
                state = summarize(policy, start + delta)
                self.assertEqual(state["next_chrome_launch_day_wait_sec"], 0)
                self.assertGreater(state["next_chrome_launch_wait_sec"], 0)
                self.assertEqual(state["chrome_launches_recovery"], 2)
        allowed, why, _ = gov.check_chrome_launch_allowed(policy, start + 1801)
        self.assertFalse(allowed)
        self.assertIn("2/2", why)
        # 写入视频双达标（首条成功起 >=90m 且 >=8 条 OK）后自动毕业，释放恢复窗冷启锁，仅受 24h 8 次总限约束
        data = gov.load()
        for k in range(8):
            data["events"].append({
                "ts": start + 100 + k * 600,
                "action": "i2v",
                "outcome": "OK",
                "exit_code": 0,
                "recaptcha_tokens": 1,
                "chrome_launch": False,
                "session_mode": "daemon_reused",
            })
        gov.save(data)
        grad_ts = start + 100 + 5400
        state_grad = gov.summarize(policy, grad_ts)
        self.assertFalse(state_grad["recent_waf_recovery"])
        self.assertEqual(state_grad["chrome_launches_recovery"], 0)
        self.assertEqual(state_grad["next_chrome_launch_wait_sec"], 0)
        for delta in (5600, 6500):
            launch(start + delta)
        self.assertEqual(gov.check_chrome_launch_allowed(policy, start + 7400)[2], 86400 - 12400)

    def test_recovery_chrome_launch_rolling_window_prevents_deadlock(self):
        gov = guard.TrafficGovernor(self.ledger)
        start = guard.now_ts() - 15000
        policy = guard.TrafficPolicy()
        data = gov.load()
        data["last_waf_ts"] = start
        # Two post-WAF Chrome launches + 7/8 video OKs (>90m elapsed, 1 OK short of graduation)
        data["events"] = [
            {"ts": start + 100, "action": "chrome_launch", "chrome_launch": True, "chrome_launch_id": "rec-1", "session_mode": "daemon_init", "outcome": "OK", "exit_code": 0},
            {"ts": start + 3000, "action": "chrome_launch", "chrome_launch": True, "chrome_launch_id": "rec-2", "session_mode": "daemon_init", "outcome": "OK", "exit_code": 0},
        ] + [
            {"ts": start + 200 + k * 700, "action": "i2v", "outcome": "OK", "exit_code": 0, "recaptcha_tokens": 1, "chrome_launch": False, "session_mode": "daemon_reused"}
            for k in range(7)
        ]
        gov.save(data)
        # Inside 90m rolling window of launch #1 (start+100 + 5400 = start+5500): still 2/2 blocked with exact countdown
        ts_inside = start + 5000
        st_inside = gov.summarize(policy, ts_inside)
        self.assertTrue(st_inside["recent_waf_recovery"])
        self.assertEqual(st_inside["post_waf_ok_count"], 7)
        self.assertEqual(st_inside["chrome_launches_recovery"], 2)
        self.assertEqual(st_inside["next_chrome_launch_recovery_wait_sec"], 500.0)
        self.assertFalse(gov.check_chrome_launch_allowed(policy, ts_inside)[0])
        # Once launch #1 slides out of the 90m rolling window (> start+5500), recovery launch unblocks (1/2) — no infinite deadlock!
        ts_after = start + 6000
        st_after = gov.summarize(policy, ts_after)
        self.assertTrue(st_after["recent_waf_recovery"])
        self.assertEqual(st_after["post_waf_ok_count"], 7)
        self.assertEqual(st_after["chrome_launches_recovery"], 1)
        self.assertEqual(st_after["next_chrome_launch_recovery_wait_sec"], 0.0)
        self.assertTrue(gov.check_chrome_launch_allowed(policy, ts_after)[0])

    def test_chrome_launch_overnight_rest_resets_day_budget_safely(self):
        gov = guard.TrafficGovernor(self.ledger)
        policy = guard.TrafficPolicy()
        base = guard.now_ts() - 50000
        data = gov.load()
        # 已累计 8 次冷启，最后一次活动在 base + 7000
        data["events"] = [
            {
                "ts": base + k * 1000,
                "action": "chrome_launch",
                "chrome_launch": True,
                "chrome_launch_id": f"night-{k}",
                "session_mode": "daemon_init",
                "outcome": "OK",
                "exit_code": 0,
            }
            for k in range(8)
        ]
        gov.save(data)
        # 1) 刚过 20 分钟（< 30m）：不触发大休重置，仍拦截 8/8
        ts_short = base + 7000 + 1200
        st_short = gov.summarize_image(policy, ts_short)
        self.assertFalse(st_short["chrome_launch_overnight_reset_applied"])
        self.assertEqual(st_short["chrome_launches_day"], 8)
        self.assertFalse(gov.check_chrome_launch_allowed(policy, ts_short)[0])

        # 2) 连续静默满 30 分钟（1800s）且无活跃 403/无熔断/非恢复期：自动截断清零恢复 0/8
        ts_rest = base + 7000 + 1800
        st_rest = gov.summarize_image(policy, ts_rest)
        self.assertTrue(st_rest["chrome_launch_overnight_reset_applied"])
        self.assertEqual(st_rest["chrome_launches_day"], 0)
        self.assertEqual(st_rest["chrome_launches_24h_hard"], 8)
        self.assertEqual(st_rest["max_chrome_launches_24h_hard"], 20)
        self.assertEqual(st_rest["next_chrome_launch_day_wait_sec"], 0.0)
        self.assertTrue(gov.check_chrome_launch_allowed(policy, ts_rest)[0])

        # 3) 醒后新启 1 次 Chrome，大休前的 8 次历史绝不死灰复燃，日窗只计 1/8，24h 硬顶计 9/20
        with patch.object(guard, "now_ts", return_value=ts_rest + 60):
            gov.record_chrome_launch("after-rest-1", "daemon_init")
        st_after_wake = gov.summarize_image(policy, ts_rest + 120)
        self.assertTrue(st_after_wake["chrome_launch_overnight_reset_applied"])
        self.assertEqual(st_after_wake["chrome_launches_day"], 1)
        self.assertEqual(st_after_wake["chrome_launches_24h_hard"], 9)
        self.assertTrue(gov.check_chrome_launch_allowed(policy, ts_rest + 120)[0])

        # 4a) 若 24h 内已有过 403（即使已毕业），30m 日内大休绝不允许清零冷启历史（防同日高热再启第 9 次撞 403）
        data = gov.load()
        data["last_waf_ts"] = base + 6500
        data["waf_graduated_ts"] = base + 6600
        gov.save(data)
        st_grad = gov.summarize_image(policy, ts_rest + 120)
        self.assertFalse(st_grad["recent_waf_recovery"])
        self.assertEqual(st_grad["waf_hits_24h"], 1)
        self.assertFalse(st_grad["chrome_launch_overnight_reset_applied"])
        self.assertEqual(st_grad["chrome_launches_day"], 9)
        self.assertFalse(gov.check_chrome_launch_allowed(policy, ts_rest + 120)[0])

        # 4b) 若处于活跃 403 熔断或未毕业恢复期（即使静默 >= 30m），严禁大休清零
        data["waf_graduated_ts"] = 0.0
        gov.save(data)
        st_ungrad = gov.summarize_image(policy, ts_rest + 120)
        self.assertTrue(st_ungrad["recent_waf_recovery"])
        self.assertFalse(st_ungrad["chrome_launch_overnight_reset_applied"])
        self.assertEqual(st_ungrad["chrome_launches_day"], 9)
        self.assertFalse(gov.check_chrome_launch_allowed(policy, ts_rest + 120)[0])

        # 5) 若常驻 daemon 持续干活（无 >=30m 连续静默缺口），绝不误判为大休
        data["last_waf_ts"] = 0.0
        data["waf_graduated_ts"] = 0.0
        for step in range(1, 3):
            data["events"].append({
                "ts": base + 7000 + step * 700,
                "action": "image_t2i",
                "outcome": "OK",
                "exit_code": 0,
                "chrome_launch": False,
                "session_mode": "daemon_reused",
            })
        gov.save(data)
        st_busy = gov.summarize_image(policy, ts_rest + 120)
        self.assertFalse(st_busy["chrome_launch_overnight_reset_applied"])
        self.assertEqual(st_busy["chrome_launches_day"], 9)
        self.assertFalse(gov.check_chrome_launch_allowed(policy, ts_rest + 120)[0])

        # 6) 24h 硬顶 20 次兜底：即便每 30m 大休清零日窗，滚满 20 次仍硬拦防死循环狂启
        data["events"] = [
            {
                "ts": base + k * 2000,
                "action": "chrome_launch",
                "chrome_launch": True,
                "chrome_launch_id": f"hard-{k}",
                "session_mode": "daemon_init",
                "outcome": "OK",
                "exit_code": 0,
            }
            for k in range(20)
        ]
        gov.save(data)
        ts_hard = base + 19 * 2000 + 2500
        st_hard = gov.summarize_image(policy, ts_hard)
        self.assertTrue(st_hard["chrome_launch_overnight_reset_applied"])
        self.assertEqual(st_hard["chrome_launches_day"], 0)
        self.assertEqual(st_hard["chrome_launches_24h_hard"], 20)
        self.assertGreater(st_hard["next_chrome_launch_24h_hard_wait_sec"], 0.0)
        allowed_h, reason_h, _ = gov.check_chrome_launch_allowed(policy, ts_hard)
        self.assertFalse(allowed_h)
        self.assertIn("24h 硬顶", reason_h)

        # 7) 养号期默认禁用日内大休清零且 24h 硬顶绑定 max_chrome_launches_day=2（2h28m 下午间歇绝不绕过 2/日 上限）
        nurture_policy = guard.TrafficPolicy(
            max_chrome_launches_15m=1,
            max_chrome_launches_day=2,
            chrome_launch_overnight_rest_sec=0.0,
            max_chrome_launches_24h_hard=2,
        )
        data["events"] = [
            {"ts": base + k * 4000, "action": "chrome_launch", "chrome_launch": True,
             "chrome_launch_id": f"nur-{k}", "session_mode": "daemon_init", "outcome": "OK", "exit_code": 0}
            for k in range(2)
        ]
        gov.save(data)
        # 休 2h28m（8880s）仍严格拦截第 3 次启动，直满滚动 24h 才放行
        st_nur_mid = gov.summarize_image(nurture_policy, base + 4000 + 8880)
        self.assertFalse(st_nur_mid["chrome_launch_overnight_reset_applied"])
        self.assertEqual(st_nur_mid["chrome_launches_day"], 2)
        self.assertEqual(st_nur_mid["chrome_launches_24h_hard"], 2)
        self.assertFalse(gov.check_chrome_launch_allowed(nurture_policy, base + 4000 + 8880)[0])
        self.assertTrue(gov.check_chrome_launch_allowed(nurture_policy, base + 86401)[0])

    def test_chrome_launch_overnight_reset_in_long_tail_nurture_recovery(self):
        gov = guard.TrafficGovernor(self.ledger)
        policy = guard.TrafficPolicy(
            max_chrome_launches_15m=1,
            max_chrome_launches_day=2,
            waf_recovery_probe_count=4,
        )
        now = guard.now_ts()
        last_waf = now - 47 * 3600  # 47h 前 403，24h 内 0 次 403
        data = gov.load()
        data["last_waf_ts"] = last_waf
        data["waf_timestamps"] = [last_waf]
        data["waf_graduated_ts"] = 0.0
        # 34h 前完成 2 条探针 + 昨晚 11h~10h 前再启 2 次 Chrome 并完成 2 条（共 4 条探针全过，但未满 15 条毕业）
        data["events"] = [
            {"ts": now - 34 * 3600, "action": "image_i2i", "outcome": "OK", "exit_code": 0, "chrome_launch": False},
            {"ts": now - 33.8 * 3600, "action": "image_i2i", "outcome": "OK", "exit_code": 0, "chrome_launch": False},
            {"ts": now - 11 * 3600, "action": "chrome_launch", "outcome": "OK", "exit_code": 0,
             "chrome_launch": True, "chrome_launch_id": "nurture-1", "session_mode": "daemon_init"},
            {"ts": now - 10.7 * 3600, "action": "image_i2i", "outcome": "OK", "exit_code": 0, "chrome_launch": False},
            {"ts": now - 10 * 3600, "action": "chrome_launch", "outcome": "OK", "exit_code": 0,
             "chrome_launch": True, "chrome_launch_id": "nurture-2", "session_mode": "daemon_init"},
            {"ts": now - 9.8 * 3600, "action": "image_i2i", "outcome": "OK", "exit_code": 0, "chrome_launch": False},
        ]
        gov.save(data)

        # 1) 静默 9.8h (>=7.5h)、24h 0次403、探针已满 4/4 且 60m 恢复时长窗已过：允许触发隔夜重置恢复 0/2
        st = gov.summarize_image(policy, now)
        self.assertTrue(st["recent_waf_recovery"])
        self.assertFalse(st["in_waf_probe_phase"])
        self.assertEqual(st["waf_hits_24h"], 0)
        self.assertTrue(st["chrome_launch_overnight_reset_applied"])
        self.assertEqual(st["chrome_launches_day"], 0)
        self.assertEqual(st["next_chrome_launch_wait_sec"], 0.0)
        self.assertTrue(gov.check_chrome_launch_allowed(policy, now)[0])

        # 2) 若仍在探针期（仅 3/4 OK），即使静默 >=7.5h 且 24h 0次403，仍严禁隔夜重置
        data["events"].pop()  # 去掉第 4 条 OK
        gov.save(data)
        st_probe = gov.summarize_image(policy, now)
        self.assertTrue(st_probe["in_waf_probe_phase"])
        self.assertFalse(st_probe["chrome_launch_overnight_reset_applied"])
        self.assertEqual(st_probe["chrome_launches_day"], 2)
        self.assertFalse(gov.check_chrome_launch_allowed(policy, now)[0])

    def test_recovery_probe_jitter_subtracts_elapsed(self):
        gov = guard.TrafficGovernor(self.ledger)
        now = guard.now_ts()
        data = gov.load()
        data["last_waf_ts"] = now - 100
        gov.save(data)
        with patch.object(guard, "now_ts", return_value=now):
            gov.record_event("image_t2i", "", "image", 0, "OK", chrome_launch=False)
        for summarize in (gov.summarize, gov.summarize_image):
            s = summarize(guard.TrafficPolicy(), now + 10)
            self.assertEqual((s["waf_probe_gap_min_sec"], s["waf_probe_gap_max_sec"]), (180, 300))
        samples = [runner._calc_gap_sleep(s, 0, False, now + 10) for _ in range(32)]
        self.assertTrue(all(170 <= x <= 290 for x in samples))
        self.assertGreater(len(set(samples)), 1)

    def test_thinking_level_sdk_compatibility_and_proxy_diagnostics(self):
        from enum import Enum
        from flow_session_worker import _thinking_options

        class Level(Enum):
            HIGH = "high"
        rt = {"GenerateImageRequest": lambda thinking_level: None, "ThinkingLevel": Level}
        self.assertEqual(_thinking_options(rt, "high"), ({"thinking_level": Level.HIGH}, ""))
        rt["GenerateImageRequest"] = lambda prompt: None
        opts, diagnostic = _thinking_options(rt, "high")
        self.assertEqual(opts, {})
        self.assertIn("thinking_level", diagnostic)
        self.assertEqual(_thinking_options(rt, "invalid"), ({}, ""))
        for key in ("GFLOW_CLI_BROWSER_PROXY", "https_proxy", "HTTP_PROXY", "all_proxy"):
            env, diag = guard.resolve_flow_runtime_env("auto", {key: "private"})
            self.assertEqual(env["GFLOW_CLI_TRANSPORT"], "ui_automation")
            self.assertEqual(diag["reason"], "proxy_requires_browser")
            self.assertNotIn("private", str(diag))
        self.assertFalse(guard.has_proxy_configured({"HTTP_PROXY": " "})[0])

    def test_idle_timeout_across_sleep(self):
        from flow_session_worker import _WarmPageLifecycle
        for mono, wall in [(1901, 1901), (101, 1901), (1900, 1)]:
            with patch("time.monotonic", return_value=100), patch("time.time", return_value=100):
                pool = _WarmPageLifecycle()
                pool.record_mint()
            with patch("time.monotonic", return_value=mono), patch("time.time", return_value=wall):
                self.assertTrue(pool.rotation_reason().startswith("idle_rearm_required("))
                self.assertGreaterEqual(pool.status_fields()["page_idle_sec"], 1800)
                pool.reset()
                self.assertIsNone(pool.rotation_reason())
                self.assertEqual(pool.status_fields()["page_idle_sec"], 0)

    def test_model_pool_breaker_isolation(self) -> None:
        gov = guard.TrafficGovernor(self.ledger)
        policy = guard.TrafficPolicy()
        gov.trip_model_breaker("nano_pro", "daily limit reached")

        ok_pro, _, _, rc_pro, _ = gov.check_image_pre_submit("t2i", "nano-pro", policy)
        self.assertFalse(ok_pro)
        self.assertEqual(rc_pro, guard.EXIT_MODEL_QUOTA)

        ok_n2, _, _, rc_n2, _ = gov.check_image_pre_submit("t2i", "nano2", policy)
        self.assertTrue(ok_n2)
        self.assertEqual(rc_n2, guard.EXIT_OK)

        ok_up, _, _, rc_up, _ = gov.check_image_pre_submit("image_upscale", "upscale", policy, scale="4k")
        self.assertTrue(ok_up)
        self.assertEqual(rc_up, guard.EXIT_OK)

    def test_waf_recovery_widens_effective_min_gap(self) -> None:
        gov = guard.TrafficGovernor(self.ledger)
        policy = guard.TrafficPolicy()
        gov.trip_breaker("WAF 403", requires_manual_reset=True, is_waf=True)
        gov.reset_breaker(force=True)
        dt_now = datetime.now(timezone.utc)
        non_peak_dt = dt_now.replace(hour=18 if 14 <= dt_now.hour < 17 else dt_now.hour)
        non_peak_ts = non_peak_dt.timestamp()
        if non_peak_dt.hour != dt_now.hour:
            d = gov.load()
            d["last_waf_ts"] = non_peak_ts - 60.0
            d["last_waf_cooldown_until_ts"] = non_peak_ts + 2700.0
            gov.save(d)
        summary = gov.summarize_image(policy, current_ts=non_peak_ts)
        self.assertFalse(summary["is_peak_hours"])
        self.assertTrue(summary["recent_waf_recovery"])
        self.assertGreaterEqual(summary["effective_min_gap_sec"], 55.0)

    def test_peak_hours_utc15(self) -> None:
        gov = guard.TrafficGovernor(self.ledger)
        utc_15 = datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc).timestamp()

        # V2 默认 apply_peak_slowdown=False：付费号 UTC 14-17 不压缩 WAF 窗口与间隔
        p_allow = guard.TrafficPolicy(block_peak_hours=False)
        allowed, _, _, rc, summary = gov.check_image_pre_submit("t2i", "nano2", p_allow, current_ts=utc_15)
        self.assertTrue(summary["is_peak_hours"])
        self.assertFalse(summary["apply_peak_slowdown"])
        self.assertEqual(summary["effective_max_recaptcha_per_window"], 8)
        self.assertEqual(summary["effective_min_gap_sec"], 35.0)
        self.assertTrue(allowed)
        self.assertEqual(rc, guard.EXIT_OK)

        # 显式开启 apply_peak_slowdown=True（如免费号时段降速）才收紧至 6/10m 与 >=50s
        p_slow = guard.TrafficPolicy(block_peak_hours=False, apply_peak_slowdown=True)
        allowed_s, _, _, rc_s, summary_s = gov.check_image_pre_submit("t2i", "nano2", p_slow, current_ts=utc_15)
        self.assertTrue(summary_s["is_peak_hours"])
        self.assertTrue(summary_s["apply_peak_slowdown"])
        self.assertEqual(summary_s["effective_max_recaptcha_per_window"], 6)
        self.assertGreaterEqual(summary_s["effective_min_gap_sec"], 50.0)
        self.assertTrue(allowed_s)
        self.assertEqual(rc_s, guard.EXIT_OK)

        p_block = guard.TrafficPolicy(block_peak_hours=True)
        allowed_b, _, _, rc_b, summary_b = gov.check_image_pre_submit("t2i", "nano2", p_block, current_ts=utc_15)
        self.assertTrue(summary_b["is_peak_hours"])
        self.assertFalse(allowed_b)
        self.assertEqual(rc_b, guard.EXIT_TRAFFIC_CAP)

    def test_shared_recaptcha_10m_window_cap_excludes_character(self) -> None:
        gov = guard.TrafficGovernor(self.ledger)
        policy = guard.TrafficPolicy(
            cross_modal_cooldown_sec=0,
            waf_window_sec=600.0,
            max_recaptcha_per_window=8,
            max_per_hour=20,
            character_setup_cooldown_sec=0.0,
        )
        # 4 张生图 + 3 段视频 + 1 次图片放大 = 8 次生成提交令牌；另加 5 次 character 建档（0 token）
        for i in range(4):
            gov.record_event("image_t2i", "ep01", f"img_{i}", 0.0, "OK", model="nano2", quota_pool="nano2_shared")
        for i in range(3):
            gov.record_event("i2v", "ep01", f"seg_{i}", 10.0, "OK", model="veo-3.1-lite")
        gov.record_event("image_upscale", "ep01", "img_0", 0.0, "OK", model="4k", quota_pool="image_upscale_4k")
        for i in range(5):
            gov.record_event("character", "ep01", f"char_{i}", 0.0, "OK")

        # 合并计数精确等于 8（不计 character），图像和视频双通道均被立即拦截
        ok_img, _, reason_img, rc_img, s_img = gov.check_image_pre_submit("image_t2i", "nano2", policy)
        self.assertEqual(s_img["waf_window_tokens"], 8)
        self.assertFalse(ok_img)
        self.assertEqual(rc_img, guard.EXIT_TRAFFIC_CAP)
        self.assertIn("生成提交令牌", reason_img)

        ok_vid, _, reason_vid, rc_vid = gov.check_pre_submit(10.0, 0.0, policy)
        self.assertFalse(ok_vid)
        self.assertEqual(rc_vid, guard.EXIT_TRAFFIC_CAP)
        self.assertIn("生成提交令牌", reason_vid)

        # 605 秒后滑动窗口滑出，双通道自动恢复放行
        future_ts = guard.now_ts() + 605.0
        ok_img2, _, _, rc_img2, s_img2 = gov.check_image_pre_submit("image_t2i", "nano2", policy, current_ts=future_ts)
        self.assertEqual(s_img2["waf_window_tokens"], 0)
        self.assertTrue(ok_img2)
        self.assertEqual(rc_img2, guard.EXIT_OK)

        ok_vid2, _, _, rc_vid2 = gov.check_pre_submit(10.0, 0.0, policy, current_ts=future_ts)
        self.assertTrue(ok_vid2)
        self.assertEqual(rc_vid2, guard.EXIT_OK)

    def test_character_setup_cooldown_and_waf_recovery_two_stage_probe(self) -> None:
        gov = guard.TrafficGovernor(self.ledger)
        policy = guard.TrafficPolicy(max_recaptcha_per_window=8, max_per_hour=50, max_per_day=100)

        # (a) 建卡后默认 15m (900s) 冷却：+120s 拦截视频与生图，但放行建卡；+905s 后双域放行
        gov.record_event("character", "ep01", "RoleHero", 0.0, "OK")
        t0 = guard.now_ts()
        t_120 = t0 + 120.0
        ok_vid, _, _, rc_vid = gov.check_pre_submit(10.0, 0.0, policy, current_ts=t_120, action_type="video")
        self.assertFalse(ok_vid)
        self.assertEqual(rc_vid, guard.EXIT_TRAFFIC_CAP)

        ok_img, _, _, rc_img, _ = gov.check_image_pre_submit("image_t2i", "nano2", policy, current_ts=t_120)
        self.assertFalse(ok_img)
        self.assertEqual(rc_img, guard.EXIT_TRAFFIC_CAP)

        ok_char, _, _, rc_char = gov.check_pre_submit(0.0, 0.0, policy, current_ts=t_120, action_type="character")
        self.assertTrue(ok_char)
        self.assertEqual(rc_char, guard.EXIT_OK)

        t_905 = t0 + 905.0
        ok_vid_after, _, _, rc_vid_after = gov.check_pre_submit(10.0, 0.0, policy, current_ts=t_905, action_type="video")
        self.assertTrue(ok_vid_after)
        self.assertEqual(rc_vid_after, guard.EXIT_OK)

        ok_img_after, _, _, rc_img_after, _ = gov.check_image_pre_submit("image_t2i", "nano2", policy, current_ts=t_905)
        self.assertTrue(ok_img_after)
        self.assertEqual(rc_img_after, guard.EXIT_OK)

        # (b) 触发 1 次 WAF 并人工复位后（24h 恢复期内）：
        #     10m 窗压回 6、建卡冷却翻倍至 1800s、前 2 条成功之间强制两阶探针间隔 >= 180s
        gov.trip_breaker("WAF 403 exit=10", requires_manual_reset=True, is_waf=True)
        gov.reset_breaker(force=True)

        v_sum = gov.summarize(policy, current_ts=guard.now_ts() + 5.0)
        self.assertTrue(v_sum["recent_waf_recovery"])
        self.assertEqual(v_sum["effective_max_recaptcha_per_window"], 6)

        gov.record_event("character", "ep01", "RoleHero2", 0.0, "OK")
        t_char = guard.now_ts()
        ok_vid_950, _, _, rc_vid_950 = gov.check_pre_submit(
            10.0, 0.0, policy, current_ts=t_char + 950.0, action_type="video"
        )
        self.assertFalse(ok_vid_950)
        self.assertEqual(rc_vid_950, guard.EXIT_TRAFFIC_CAP)

        ok_img_950, _, _, rc_img_950, _ = gov.check_image_pre_submit(
            "image_t2i", "nano2", policy, current_ts=t_char + 950.0
        )
        self.assertFalse(ok_img_950)
        self.assertEqual(rc_img_950, guard.EXIT_TRAFFIC_CAP)

        ok_vid_1805, _, _, rc_vid_1805 = gov.check_pre_submit(
            10.0, 0.0, policy, current_ts=t_char + 1805.0, action_type="video"
        )
        self.assertTrue(ok_vid_1805)
        self.assertEqual(rc_vid_1805, guard.EXIT_OK)

        ok_img_1805, _, _, rc_img_1805, _ = gov.check_image_pre_submit(
            "image_t2i", "nano2", policy, current_ts=t_char + 1805.0
        )
        self.assertTrue(ok_img_1805)
        self.assertEqual(rc_img_1805, guard.EXIT_OK)

        policy_probe = guard.TrafficPolicy(
            max_recaptcha_per_window=8,
            max_per_hour=50,
            max_per_day=100,
            character_setup_cooldown_sec=0.0,
        )
        t_probe0 = guard.now_ts()
        s0_v = gov.summarize(policy_probe, current_ts=t_probe0)
        s0_i = gov.summarize_image(policy_probe, current_ts=t_probe0)
        self.assertEqual(s0_v["post_waf_ok_count"], 0)
        self.assertGreaterEqual(s0_v["effective_min_gap_sec"], 55.0)
        self.assertLess(s0_v["effective_min_gap_sec"], 180.0)
        self.assertGreaterEqual(s0_i["effective_min_gap_sec"], 55.0)
        self.assertLess(s0_i["effective_min_gap_sec"], 180.0)

        gov.record_event("i2v", "ep01", "seg_probe_1", 10.0, "OK", model="veo-3.1-lite")
        t_probe1 = guard.now_ts()
        s1_v = gov.summarize(policy_probe, current_ts=t_probe1)
        s1_i = gov.summarize_image(policy_probe, current_ts=t_probe1)
        self.assertEqual(s1_v["post_waf_ok_count"], 1)
        self.assertTrue(s1_v["in_waf_probe_phase"])
        self.assertTrue(s1_i["in_waf_probe_phase"])
        self.assertGreaterEqual(s1_v["effective_min_gap_sec"], 180.0)
        self.assertGreaterEqual(s1_i["effective_min_gap_sec"], 180.0)

        gov.record_event("i2v", "ep01", "seg_probe_2", 10.0, "OK", model="veo-3.1-lite")
        t_probe2 = guard.now_ts()
        s2_v = gov.summarize(policy_probe, current_ts=t_probe2)
        s2_i = gov.summarize_image(policy_probe, current_ts=t_probe2)
        self.assertEqual(s2_v["post_waf_ok_count"], 2)
        self.assertFalse(s2_v["in_waf_probe_phase"])
        self.assertFalse(s2_i["in_waf_probe_phase"])
        self.assertLess(s2_v["effective_min_gap_sec"], 180.0)
        self.assertLess(s2_i["effective_min_gap_sec"], 180.0)

        # (c) 24h 内再次触发 WAF 403 -> 记录 waf_hits_24h>=2 与 3 小时 (10800s) 强制停火建议
        gov.trip_breaker("WAF 403 PUBLIC_ERROR_UNUSUAL_ACTIVITY", requires_manual_reset=True, is_waf=True)
        data = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertGreater(data["last_waf_ts"], 0.0)
        breaker = data["breaker"]
        self.assertGreaterEqual(breaker["waf_hits_24h"], 2)
        self.assertEqual(breaker["recommended_cooldown_sec"], 10800.0)
        self.assertTrue(bool(breaker.get("recommended_silent_until_iso")))
        self.assertIn("2", breaker["reason"])
        self.assertIn("3 小时", breaker["reason"])

    def test_v2_24h_waf_recovery_rate_downgrade_and_defaults(self) -> None:
        tp = guard.TrafficPolicy()
        self.assertEqual(tp.max_per_hour, 12)
        self.assertEqual(tp.waf_recovery_max_per_hour, 6)
        self.assertEqual(tp.max_per_day, 0)
        self.assertEqual(tp.waf_recovery_max_per_day, 0)
        self.assertEqual(tp.image_max_per_hour, 24)
        self.assertEqual(tp.image_waf_recovery_max_per_hour, 15)
        self.assertEqual(tp.image_nano3_daily_cap, 560)
        self.assertEqual(tp.image_pro_daily_cap, 480)
        self.assertEqual(tp.image_nano2_shared_daily_cap, 960)
        self.assertEqual(tp.image_upscale_2k_daily_cap, 460)
        self.assertEqual(tp.image_upscale_4k_daily_cap, 100)
        self.assertEqual(tp.image_s2s_gap_sec, 60.0)
        self.assertEqual(tp.image_s2s_recovery_gap_sec, 80.0)
        self.assertEqual(tp.image_finish_floor_sec, 15.0)
        self.assertEqual(tp.image_daily_heat_rest_every, 0)
        self.assertFalse(tp.apply_peak_slowdown)

        gov = guard.TrafficGovernor(self.ledger)
        gov.trip_breaker("WAF 403", requires_manual_reset=True, is_waf=True)
        gov.reset_breaker(force=True)

        base_ts = guard.now_ts() + 5.0
        # 恢复期内：视频 12->6/h、默认无 24h 次数上限（0）；图像 24->15/h
        sv = gov.summarize(tp, current_ts=base_ts)
        si = gov.summarize_image(tp, current_ts=base_ts)
        self.assertTrue(sv["recent_waf_recovery"])
        self.assertEqual(sv["effective_max_per_hour"], 6)
        self.assertEqual(sv["effective_max_per_day"], 0)
        self.assertEqual(si["effective_image_max_per_hour"], 15)

        # 写入 6 条 20 分钟前的视频事件（避开 10m WAF 窗口）-> 视频在 6/6 被拦截
        data = gov.load()
        data["events"] = [
            {
                "ts": base_ts - 1200.0 - i * 30.0,
                "submit_start_ts": base_ts - 1200.0 - i * 30.0,
                "action": "i2v",
                "episode": "ep01",
                "segment": f"seg_{i}",
                "credits": 10.0,
                "outcome": "OK",
                "exit_code": 0,
                "recaptcha_tokens": 1,
            }
            for i in range(6)
        ]
        gov.save(data)
        pol_vid = guard.TrafficPolicy(character_setup_cooldown_sec=0.0, max_daily_credits=1000.0)
        ok_v6, _, reason_v6, rc_v6 = gov.check_pre_submit(10.0, 0.0, pol_vid, current_ts=base_ts, action="i2v")
        self.assertFalse(ok_v6)
        self.assertEqual(rc_v6, guard.EXIT_TRAFFIC_CAP)
        self.assertIn("6/6", reason_v6)

        # 写入 24 条分布在 2..20 小时前的视频事件（避开 1h 和 10m 窗口）：
        # 默认无 24h 次数上限（0）应放行；显式开启保底 (60/24) 时在 24/24 拦截
        data["events"] = [
            {
                "ts": base_ts - 7200.0 - i * 1800.0,
                "submit_start_ts": base_ts - 7200.0 - i * 1800.0,
                "action": "i2v",
                "episode": "ep01",
                "segment": f"day_seg_{i}",
                "credits": 10.0,
                "outcome": "OK",
                "exit_code": 0,
                "recaptcha_tokens": 1,
            }
            for i in range(24)
        ]
        gov.save(data)
        ok_vd, _, reason_vd, rc_vd = gov.check_pre_submit(10.0, 0.0, pol_vid, current_ts=base_ts, action="i2v")
        self.assertTrue(ok_vd, reason_vd)
        self.assertEqual(rc_vd, guard.EXIT_OK)
        import dataclasses
        pol_vid_opt = dataclasses.replace(pol_vid, max_per_day=60, waf_recovery_max_per_day=24)
        ok_vd_opt, _, reason_vd_opt, rc_vd_opt = gov.check_pre_submit(10.0, 0.0, pol_vid_opt, current_ts=base_ts, action="i2v")
        self.assertFalse(ok_vd_opt)
        self.assertEqual(rc_vd_opt, guard.EXIT_TRAFFIC_CAP)
        self.assertIn("24/24", reason_vd_opt)

        # 写入 15 条 20 分钟前的生图事件 -> 图像在 15/15 小时限被拦截
        data["events"] = [
            {
                "ts": base_ts - 1200.0 - i * 30.0,
                "submit_start_ts": base_ts - 1200.0 - i * 30.0,
                "action": "image_t2i",
                "episode": "ep01",
                "segment": f"img_{i}",
                "credits": 0.0,
                "outcome": "OK",
                "exit_code": 0,
                "recaptcha_tokens": 1,
                "model": "nano2",
                "quota_pool": "nano2_shared",
            }
            for i in range(15)
        ]
        gov.save(data)
        ok_ih, _, reason_ih, rc_ih, _ = gov.check_image_pre_submit("image_t2i", "nano2", tp, current_ts=base_ts)
        self.assertFalse(ok_ih)
        self.assertEqual(rc_ih, guard.EXIT_TRAFFIC_CAP)
        self.assertIn("15/15", reason_ih)

    def test_v2_upload_429_breaker_isolation_retry_after_and_escalations(self) -> None:
        # 1) parse_retry_after_sec 支持秒数、json retryAfter 与 ISO 时间戳
        self.assertEqual(guard.parse_retry_after_sec("HTTP 429\nRetry-After: 125"), 125.0)
        self.assertEqual(guard.parse_retry_after_sec('{"retryAfter": "300s"}'), 300.0)
        future_iso = datetime.fromtimestamp(guard.now_ts() + 420.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        parsed_iso = guard.parse_retry_after_sec(f'{{"retryAfter": "{future_iso}"}}')
        self.assertGreater(parsed_iso, 350.0)
        self.assertLessEqual(parsed_iso, 430.0)

        # 2) is_upload_rate_limit 精确识别 POST /assets 429 vs 生成侧 429
        self.assertTrue(guard.is_upload_rate_limit("", "HTTP 429 Too Many Requests on POST /assets"))
        self.assertFalse(guard.is_upload_rate_limit("", "HTTP 429 requesting generations too quickly"))

        gov = guard.TrafficGovernor(self.ledger)
        pol = guard.TrafficPolicy(character_setup_cooldown_sec=0.0)

        # 3) upload_breaker 仅拦截 i2v / r2v / i2i，放行纯 t2v / upscale / t2i / image_upscale
        gov.trip_upload_breaker("POST /assets 429", cooldown_sec=3600.0)
        for blocked_vid in ("i2v", "r2v"):
            ok_b, _, _, rc_b = gov.check_pre_submit(10.0, 0.0, pol, action=blocked_vid)
            self.assertFalse(ok_b, msg=blocked_vid)
            self.assertEqual(rc_b, guard.EXIT_TRAFFIC_CAP)
        ok_i2i, _, _, rc_i2i, _ = gov.check_image_pre_submit("image_i2i", "nano2", pol)
        self.assertFalse(ok_i2i)
        self.assertEqual(rc_i2i, guard.EXIT_TRAFFIC_CAP)

        for allowed_vid in ("t2v", "upscale"):
            ok_a, _, reason_a, rc_a = gov.check_pre_submit(0.0 if allowed_vid == "upscale" else 10.0, 0.0, pol, action=allowed_vid)
            self.assertTrue(ok_a, msg=f"{allowed_vid}: {reason_a}")
            self.assertEqual(rc_a, guard.EXIT_OK)
        ok_t2i, _, reason_t2i, rc_t2i, _ = gov.check_image_pre_submit("image_t2i", "nano2", pol)
        self.assertTrue(ok_t2i, msg=reason_t2i)
        self.assertEqual(rc_t2i, guard.EXIT_OK)
        ok_up, _, reason_up, rc_up, _ = gov.check_image_pre_submit("image_upscale", "upscale", pol, scale="4k")
        self.assertTrue(ok_up, msg=reason_up)
        self.assertEqual(rc_up, guard.EXIT_OK)

        gov.reset_breaker(force=True)

        # 4) 生成侧 429 连撞从 35m (2100s) 升至 90m (5400s)
        cd1 = gov.compute_rate_limit_cooldown(pol, is_upload=False, retry_after_sec=0.0)
        self.assertEqual(cd1, 2100.0)
        cd2 = gov.compute_rate_limit_cooldown(pol, is_upload=False, retry_after_sec=0.0)
        self.assertEqual(cd2, 5400.0)

        # 5) 403 首撞 45–60m (2700–3600s) 随机冷静期 + 冷静期后 60m 恢复期自动退场，24h 内二撞仍升 3h (10800s)
        gov2 = guard.TrafficGovernor(self.root / "ledger_403_escalation.json")
        gov2.trip_breaker("WAF 403 hit 1", requires_manual_reset=True, is_waf=True)
        b1 = gov2.load()["breaker"]
        self.assertGreaterEqual(b1["recommended_cooldown_sec"], 2700.0)
        self.assertLessEqual(b1["recommended_cooldown_sec"], 3600.0)
        self.assertIn("45–60 分钟随机", b1["reason"])
        silence_until = float(b1["silence_until_ts"])
        gov2.reset_breaker(force=True)

        # 冷静期结束后 1 分钟内：处于恢复期（视频 6/h、默认无 24h 次数上限，Chrome 2/window、8/day，10m<=6）
        s_in_rec = gov2.summarize(pol, current_ts=silence_until + 60.0)
        self.assertTrue(s_in_rec["recent_waf_recovery"])
        self.assertEqual(s_in_rec["effective_max_per_hour"], 6)
        self.assertEqual(s_in_rec["effective_max_per_day"], 0)
        self.assertEqual(s_in_rec["effective_max_chrome_launches_day"], 8)
        self.assertEqual(s_in_rec["effective_max_recaptcha_per_window"], 6)

        # 冷静期结束满 60 分钟但 0 条成功探针：绝不静默跳过恢复期与两阶探针（修复死时钟 Bug）
        s_idle_after = gov2.summarize(pol, current_ts=silence_until + 3601.0)
        self.assertTrue(s_idle_after["recent_waf_recovery"])
        self.assertTrue(s_idle_after["in_waf_probe_phase"])
        self.assertEqual(s_idle_after["effective_max_per_hour"], 6)
        self.assertEqual(s_idle_after["waf_hits_24h"], 1)

        # 未毕业期间再撞 403 -> Tier 2 停火 3h (10800s)
        gov2.trip_breaker("WAF 403 hit 2", requires_manual_reset=True, is_waf=True)
        b2 = gov2.load()["breaker"]
        self.assertEqual(b2["waf_escalation_tier"], 2)
        self.assertEqual(b2["recommended_cooldown_sec"], 10800.0)
        self.assertIn("3 小时", b2["reason"])

        # Tier 2 冷却后探针仍撞 403 -> Tier 3 停火 24h (86400s) + 强制人工排障清单
        gov2.reset_breaker(force=True)
        gov2.trip_breaker("WAF 403 hit 3", requires_manual_reset=True, is_waf=True)
        b3 = gov2.load()["breaker"]
        self.assertEqual(b3["waf_escalation_tier"], 3)
        self.assertEqual(b3["recommended_cooldown_sec"], 86400.0)
        self.assertTrue(b3["manual_remediation_required"])
        self.assertIn("24 小时", b3["reason"])

        # 双达标毕业 + 毕业后 24h 内偶发 403 重回 Tier 1（不再一刀切 3h）
        gov3 = guard.TrafficGovernor(self.root / "ledger_403_dual_gate.json")
        t_hit1 = 1_800_000_000.0
        with patch.object(guard, "now_ts", return_value=t_hit1):
            gov3.record_event("i2v", "ep02", "seg_01", 0.0, "AUTH_OR_CAPTCHA", exit_code=10, is_waf=True)
            gov3.trip_breaker("WAF 403 first", requires_manual_reset=True, is_waf=True)
        b_t1 = gov3.load()["breaker"]
        self.assertEqual(b_t1["waf_escalation_tier"], 1)
        with patch.object(guard, "now_ts", return_value=t_hit1 + 3700.0):
            gov3.reset_breaker(force=True)
        # 视频仅达条数(8)未达时长(90m) -> 仍在恢复期；仅达时长未达条数 -> 仍在恢复期；双达标 -> 毕业
        t_p1 = t_hit1 + 4000.0
        for idx in range(7):
            with patch.object(guard, "now_ts", return_value=t_p1 + idx * 600.0):
                gov3.record_event("i2v", "ep02", f"seg_{idx+2}", 10.0, "OK", exit_code=0, session_mode="daemon_reused")
        s_7ok_95m = gov3.summarize(pol, current_ts=t_p1 + 5700.0)
        self.assertTrue(s_7ok_95m["recent_waf_recovery"])
        self.assertEqual(s_7ok_95m["waf_recovery_ok_remaining"], 1)
        with patch.object(guard, "now_ts", return_value=t_p1 + 5500.0):
            gov3.record_event("i2v", "ep02", "seg_9", 10.0, "OK", exit_code=0, session_mode="daemon_reused")
        s_grad = gov3.summarize(pol, current_ts=t_p1 + 5505.0)
        self.assertFalse(s_grad["recent_waf_recovery"])
        self.assertTrue(s_grad["waf_graduated"])
        self.assertEqual(s_grad["effective_max_per_hour"], 12)
        self.assertEqual(s_grad["effective_max_recaptcha_per_window"], 8)
        # 毕业后即使仍在 24h 内（如 18h 后）再次偶发 403，回落 Tier 1 (45-60m) 而非一刀切 3h
        with patch.object(guard, "now_ts", return_value=t_hit1 + 64800.0):
            gov3.record_event("i2v", "ep02", "seg_later", 0.0, "AUTH_OR_CAPTCHA", exit_code=10, is_waf=True)
            gov3.trip_breaker("WAF 403 isolated later", requires_manual_reset=True, is_waf=True)
        b_isolated = gov3.load()["breaker"]
        self.assertEqual(b_isolated["waf_escalation_tier"], 1)
        self.assertLessEqual(b_isolated["recommended_cooldown_sec"], 3600.0)

        # 图片双达标门禁：>=60m AND >=15 OK（11 连中未满 15 仍在恢复期，满 60m+15 OK 才毕业）
        gov4 = guard.TrafficGovernor(self.root / "ledger_403_img_gate.json")
        with patch.object(guard, "now_ts", return_value=t_hit1):
            gov4.trip_breaker("img WAF", requires_manual_reset=True, is_waf=True)
            gov4.reset_breaker(force=True)
        for idx in range(14):
            with patch.object(guard, "now_ts", return_value=t_hit1 + 100.0 + idx * 300.0):
                gov4.record_event("image_t2i", "ep02", f"img_{idx}", 0.0, "OK", exit_code=0, session_mode="daemon_reused")
        s_img_14 = gov4.summarize_image(pol, current_ts=t_hit1 + 4500.0)
        self.assertTrue(s_img_14["recent_waf_recovery"])
        self.assertEqual(s_img_14["waf_recovery_ok_remaining"], 1)
        with patch.object(guard, "now_ts", return_value=t_hit1 + 4600.0):
            gov4.record_event("image_t2i", "ep02", "img_14", 0.0, "OK", exit_code=0, session_mode="daemon_reused")
        s_img_15 = gov4.summarize_image(pol, current_ts=t_hit1 + 4605.0)
        self.assertFalse(s_img_15["recent_waf_recovery"])
        self.assertTrue(s_img_15["waf_graduated"])
        self.assertEqual(s_img_15["effective_image_max_per_hour"], 24)


class TestAdaptersValidationAndQC(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_generic_adapter_and_static_validation(self) -> None:
        refs = [_make_pattern_png(self.root / f"ref_{i}.png", "a") for i in range(15)]
        out_dir = self.root / "out"

        bad_json = self.root / "bad_jobs.json"
        bad_json.write_text(json.dumps({
            "jobs": [
                {"job_id": "bad_cnt_high", "prompt": "a cat", "model": "nano2", "count": 5},
                {"job_id": "bad_cnt_zero", "prompt": "a mouse", "model": "nano2", "count": 0},
                {"job_id": "bad_n2_refs", "prompt": "a dog", "model": "nano2", "refs": [str(p) for p in refs[:11]]},
                {"job_id": "bad_pro_refs", "prompt": "a bird", "model": "nano-pro", "refs": [str(p) for p in refs[:15]]},
                {
                    "job_id": "bad_space_name",
                    "prompt": "@XiaoMing walks",
                    "model": "nano2",
                    "reference_entities": ["ent-01"],
                    "reference_entity_names": ["Xiao Ming"],
                },
            ]
        }, ensure_ascii=False), encoding="utf-8")

        raw_bad, _ = adapters.load_generic_jobs(bad_json, out_dir)
        ok_bad, errs_bad, _ = adapters.validate_and_wave_jobs(raw_bad)
        self.assertFalse(ok_bad)
        joined = "\n".join(errs_bad)
        self.assertIn("count=5", joined)
        self.assertIn("count=0", joined)
        self.assertIn("bad_n2_refs", joined)
        self.assertIn("bad_pro_refs", joined)
        self.assertIn("含空格", joined)

        good_json = self.root / "good_jobs.json"
        good_json.write_text(json.dumps({
            "jobs": [
                {
                    "job_id": "ent_only",
                    "prompt": "@Hero stands in lab",
                    "model": "nano2",
                    "reference_entities": ["ent-01"],
                    "reference_entity_names": ["Hero"],
                },
                {
                    "job_id": "with_ref",
                    "prompt": "same hero in forest",
                    "model": "nano2",
                    "count": 4,
                    "refs": [str(refs[0])],
                },
                {
                    "job_id": "with_1x",
                    "prompt": "single frame hero",
                    "model": "nano-pro",
                    "count": 1,
                },
            ]
        }, ensure_ascii=False), encoding="utf-8")
        raw_good, _ = adapters.load_generic_jobs(good_json, out_dir)
        ok_good, errs_good, norm_good = adapters.validate_and_wave_jobs(raw_good)
        self.assertTrue(ok_good, msg=str(errs_good))
        self.assertEqual(norm_good[0]["subcmd"], "t2i")
        self.assertEqual(norm_good[0]["count"], 4)
        self.assertEqual(norm_good[1]["subcmd"], "i2i")
        self.assertEqual(norm_good[1]["count"], 4)
        self.assertEqual(norm_good[2]["count"], 1)

    def test_p2_adapter(self) -> None:
        proj = self.root / "proj_p2"
        batch_dir = proj / "生成批次" / "批次01"
        batch_dir.mkdir(parents=True)
        prompt_file = batch_dir / "shot01.txt"
        prompt_file.write_text("cinematic close-up of lantern", encoding="utf-8")
        ref_file = _make_pattern_png(proj / "refs" / "hero.png", "b")

        p2_json = batch_dir / "jobs.json"
        p2_json.write_text(json.dumps({
            "batch_id": "B01",
            "wave": 1,
            "aspect_ratio": "16:9",
            "jobs": [
                {
                    "unit": "S01_01",
                    "prompt_file": "shot01.txt",
                    "reference_images": ["refs/hero.png"],
                    "output_dir": "S01_01",
                    "attempt": "初始",
                }
            ],
        }, ensure_ascii=False), encoding="utf-8")

        raw_p2, meta = adapters.load_p2_jobs(p2_json)
        ok, errs, norm = adapters.validate_and_wave_jobs(raw_p2)
        self.assertTrue(ok, msg=str(errs))
        self.assertEqual(meta["batch_id"], "B01")
        self.assertEqual(norm[0]["job_id"], "S01_01")
        self.assertEqual(norm[0]["adapter"], "video-recreation-p2")
        self.assertEqual(norm[0]["subcmd"], "i2i")
        self.assertEqual(Path(norm[0]["refs"][0]).resolve(), ref_file.resolve())
        self.assertTrue(norm[0]["out_file"].endswith(".flow_raw_初始.png"))

    def test_anime_adapter(self) -> None:
        series_dir = self.root / "series"
        ep_dir = series_dir / "ep01"
        prompts_dir = ep_dir / "prompts"
        prompts_dir.mkdir(parents=True)
        ref_char = _make_pattern_png(series_dir / "refs" / "设定_示例主角A.png", "a")

        (series_dir / "series.json").write_text(json.dumps({"aspect_ratio": "16:9"}), encoding="utf-8")
        (ep_dir / "episode.json").write_text(json.dumps({
            "segments": [{"id": "S01", "storyboard_refs": ["refs/设定_示例主角A.png"]}]
        }, ensure_ascii=False), encoding="utf-8")

        sb_txt = prompts_dir / "1_故事板_S01.txt"
        sb_txt.write_text(
            "【类型：故事板｜比例 9:16｜落盘存为 storyboards/故事板_S01.png】\n"
            "====== 以下整段复制（CUT）======\n"
            "黑白铅笔九宫格故事板，示例主角A举起放大镜观察气泡。\n",
            encoding="utf-8",
        )

        raw_anime, _ = adapters.load_anime_jobs(ep_dir)
        ok, errs, norm = adapters.validate_and_wave_jobs(raw_anime)
        self.assertTrue(ok, msg=str(errs))
        self.assertEqual(len(norm), 1)
        j = norm[0]
        self.assertEqual(j["aspect"], "9:16")
        self.assertNotIn("CUT", j["prompt"])
        self.assertIn("黑白铅笔九宫格故事板", j["prompt"])
        self.assertEqual(Path(j["refs"][0]).resolve(), ref_char.resolve())
        self.assertEqual(Path(j["out_file"]).resolve(), (ep_dir / "storyboards" / "故事板_S01.png").resolve())

    def test_same_image_bug_detector(self) -> None:
        ref = _make_pattern_png(self.root / "ref.png", "a")
        exact_copy = self.root / "copy.png"
        exact_copy.write_bytes(ref.read_bytes())

        # 轻微重编码（不同 sha256 但几乎全同）
        near_copy = self.root / "near.png"
        with Image.open(ref) as im:
            im.putpixel((0, 0), (239, 240, 240))
            im.save(near_copy, format="PNG")

        different = _make_pattern_png(self.root / "diff.png", "b")

        clean_exact, info_exact = adapters.check_same_image_bug(exact_copy, [str(ref)])
        self.assertFalse(clean_exact)
        self.assertEqual(info_exact["max_similarity"], 1.0)

        clean_near, info_near = adapters.check_same_image_bug(near_copy, [str(ref)])
        self.assertFalse(clean_near)
        self.assertGreaterEqual(info_near["max_similarity"], 0.96)

        clean_diff, _ = adapters.check_same_image_bug(different, [str(ref)])
        self.assertTrue(clean_diff)

        # 暗夜大远景模拟：JPEG q=75 重编码仍拦（False），但局部小区域出现新主体（模拟阳台人物）放行并记录 gray32_mae+local_tile_diff
        dark_scene = self.root / "dark_scene.png"
        im_dark = Image.new("RGB", (512, 512), (16, 20, 26))
        d_dark = ImageDraw.Draw(im_dark)
        d_dark.rectangle([0, 280, 512, 512], fill=(24, 28, 34))
        d_dark.rectangle([160, 180, 350, 280], fill=(38, 34, 30))
        im_dark.save(dark_scene, format="PNG")

        dark_jpeg_copy = self.root / "dark_scene_q75.jpg"
        im_dark.save(dark_jpeg_copy, format="JPEG", quality=75)
        clean_dark_jpeg, info_dark_jpeg = adapters.check_same_image_bug(dark_jpeg_copy, [str(dark_scene)])
        self.assertFalse(clean_dark_jpeg)
        self.assertEqual(info_dark_jpeg["method"], "gray32_mae+local_tile_diff")
        self.assertLess(info_dark_jpeg["max_tile_mae"], 0.03)

        dark_local_edit = self.root / "dark_scene_balcony_edit.jpg"
        im_edit = im_dark.copy()
        d_edit = ImageDraw.Draw(im_edit)
        # 在 ~64x64 局部块新增亮色人物与窗口暖光（全局 gray32 仍 >= 0.96，但局部 tile MAE 显著大于 0.03）
        d_edit.rectangle([210, 195, 270, 255], fill=(215, 175, 130))
        im_edit.save(dark_local_edit, format="JPEG", quality=92)
        clean_local_edit, info_local_edit = adapters.check_same_image_bug(dark_local_edit, [str(dark_scene)])
        self.assertTrue(clean_local_edit)
        self.assertEqual(info_local_edit["method"], "gray32_mae+local_tile_diff")
        self.assertGreaterEqual(info_local_edit["max_similarity"], 0.96)
        self.assertGreaterEqual(info_local_edit["max_tile_mae"], 0.03)

    def test_qc_contact_sheets_and_compare_sheet(self) -> None:
        items: list[dict[str, Any]] = []
        for idx in range(8):
            p = _make_pattern_png(self.root / "imgs" / f"j{idx}.png", "a" if idx % 2 == 0 else "b")
            items.append({
                "job_id": f"job_{idx + 1:02d}",
                "model": "nano2",
                "out_file": str(p),
                "media_id": f"m_{idx}",
                "prompt": "test prompt",
                "max_similarity": 0.1,
            })

        res = qc.build_qc_contact_sheets(items, self.root / "qc", per_page=6)
        self.assertEqual(len(res["pages"]), 2)
        self.assertLessEqual(len(res["pages"][0]["jobs"]), 6)
        self.assertLessEqual(len(res["pages"][1]["jobs"]), 6)
        self.assertTrue(Path(res["manifest_path"]).is_file())
        for pg in res["pages"]:
            self.assertTrue(Path(pg["contact_sheet"]).is_file())

        img_1k = _make_pattern_png(self.root / "1k.png", "a", size=(256, 256))
        img_4k = _make_pattern_png(self.root / "4k.png", "a", size=(512, 512))
        cmp_png = self.root / "compare" / "1k_vs_4k.png"
        self.assertTrue(qc.build_upscale_compare_sheet(img_1k, img_4k, cmp_png, label="job_01"))
        self.assertTrue(cmp_png.is_file())

        pick_png = self.root / "pick" / "pick_4x.png"
        self.assertTrue(qc.build_pick_grid_sheet([Path(it["out_file"]) for it in items[:4]], pick_png, label="job_pick"))
        self.assertTrue(pick_png.is_file())


class TestRunnerEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ledger = self.root / "ledger.json"
        self.lock = self.root / "flow.lock"
        self.gflow_bin, self.mock_cfg, self.mock_log = _write_mock_gflow(self.root)
        self.enterContext(patch.dict(os.environ, {"GFLOW_CLI_PROFILE": "offline", "FLOW_ACCOUNTS_CONFIG": "off"}))
        lock_patch = patch.object(
            runner,
            "SingleFlightLock",
            side_effect=lambda lock_path=None, stale_after_sec=3600.0: guard.SingleFlightLock(
                self.lock if lock_path is None else lock_path,
                stale_after_sec=stale_after_sec,
            ),
        )
        lock_patch.start()
        self.addCleanup(lock_patch.stop)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _base_flags(self) -> list[str]:
        return ["--ledger-path", str(self.ledger), "--gflow-bin", str(self.gflow_bin)]

    def _run_flags(self, work_dir: Path) -> list[str]:
        return [
            "--work-dir", str(work_dir),
            "--lock-path", str(self.lock),
            "--no-sleep",
            *self._base_flags(),
        ]

    def test_offline_doctor_and_status(self):
        with patch.object(runner, "_run_gflow", return_value=subprocess.CompletedProcess([], 0, "0.114.0", "")) as version:
            rc, out, err = _run_cli(["doctor", *self._base_flags()])
            self.assertEqual(rc, 0, err)
            report = json.loads(out)
            self.assertTrue(report["ok"])
            self.assertEqual(report["auth_status"]["skip_reason"], "offline")
            self.assertEqual(report["credits_probe"]["skip_reason"], "offline")
            version.assert_called_once()
            self.assertEqual(version.call_args.args[1], ["--version"])
        rc, out, err = _run_cli(["status", "--work-dir", str(self.root), *self._base_flags()])
        self.assertEqual(rc, 0, err)
        self.assertIn("image_traffic", json.loads(out))
        self.assertEqual(json.loads(out)["session_mode"], report["session_mode"])
        self.assertFalse(self.ledger.exists())

    def test_nested_project_refs_and_media_map(self):
        batch = self.root / "分集" / "第01集" / "生成批次" / "wave" / "batch"
        batch.mkdir(parents=True)
        (self.root / "中间文件").mkdir()
        original = _make_pattern_png(self.root / "refs" / "a.png")
        _make_pattern_png(batch / "refs" / "a.png")
        (batch / "prompt.txt").write_text("example")
        source = batch / "jobs.json"
        guard.atomic_write_json(source, {"project_id": "p", "jobs": [
            {"unit": "u", "prompt_file": "prompt.txt", "refs": ["refs/a.png"], "thinking_level": "medium"}]})
        jobs, _ = adapters.load_p2_jobs(source)
        self.assertEqual(jobs[0]["refs"], [str(original)])
        uid = "12345678-1234-1234-1234-123456789012"
        mapping = {"project_id": "p", "map": {str(original): uid}}
        self.assertEqual(adapters.apply_project_media_id_map(jobs, mapping, "other"), jobs)
        mapped = adapters.apply_project_media_id_map(jobs, mapping, "p")
        self.assertEqual(mapped[0]["refs"], [uid])
        self.assertEqual(mapped[0]["meta"]["reused_media_refs"], {str(original): uid})
        self.assertEqual(jobs[0]["refs"], [str(original)])
        self.assertEqual(runner._job_for_project(mapped[0], "other")["refs"], [str(original)])
        self.assertEqual(adapters.load_p2_jobs(source, project_root=batch)[0][0]["refs"], [str(batch / "refs/a.png")])
        map_path = self.root / "map.json"
        guard.atomic_write_json(map_path, mapping)
        rc, _, err = _run_cli(["plan", "--work-dir", str(self.root), "--jobs-file", str(source),
                               "--adapter", "video-recreation-p2", "--reuse-project-media-map", str(map_path),
                               "--thinking-level", "high", *self._base_flags()])
        self.assertEqual(rc, 0, err)
        plan = guard.load_json_safe(self.root / "flow_image_plan.json")
        self.assertTrue(plan["group_by_refs"])
        self.assertEqual(plan["jobs"][0]["refs"], [uid])
        self.assertEqual(plan["jobs"][0]["thinking_level"], "high")

    def test_deferred_p2_picks_and_manual_review(self):
        work = self.root / "work"
        ids = ["pass", "commit_fail", "manual", "fail"]
        source = self.root / "jobs.json"
        (self.root / "prompt.txt").write_text("shot")
        guard.atomic_write_json(source, {"jobs": [{"unit": jid, "prompt_file": "prompt.txt"} for jid in ids]})
        rc, _, err = _run_cli(["plan", "--work-dir", str(work), "--jobs-file", str(source),
                               "--adapter", "video-recreation-p2", *self._base_flags()])
        self.assertEqual(rc, 0, err)
        with patch.object(runner, "commit_adapter_output") as early:
            rc, out, err = _run_cli(["run", *self._run_flags(work)])
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out)["completed"], 4)
            early.assert_not_called()
        state_path = work / "flow_image_state.json"
        self.assertTrue(all(x["commit_status"] == "DEFERRED_FOR_QC" for x in guard.load_json_safe(state_path)["jobs"].values()))
        flags = ["qc-prep", "--work-dir", str(work), *self._base_flags()]
        rc, out, err = _run_cli(flags)
        self.assertEqual(rc, 0, err)
        for job in json.loads(out)["pages"][0]["jobs"]:
            self.assertEqual(len(job["candidates"]), 4)
            self.assertTrue(Path(job["pick_grid"]).is_file())
        result = self.root / "result.json"
        notes = {"defect_notes": ["手部缺陷"], "candidate_notes": {"2": "手指重叠"}}
        guard.atomic_write_json(result, {"items": {
            "pass": {"qc_status": "PASS", "pick_index": 2},
            "commit_fail": {"qc_status": "PASS", "pick_index": 3},
            "manual": {"qc_status": "MANUAL_REVIEW", "pick_index": 2, **notes},
            "fail": {"qc_status": "FAIL", "reason": "背景错误", **notes}}})
        with patch.object(adapters.subprocess, "run", side_effect=[
            subprocess.CompletedProcess([], 0, "", ""), subprocess.CompletedProcess([], 1, "", "fixture error")
        ]) as save:
            rc, out, err = _run_cli([*flags, "--apply-qc-result", str(result)])
            self.assertEqual(rc, 1, err)
            self.assertEqual([call.args[0][2] for call in save.call_args_list], ["save-unit", "save-unit"])
        receipt = json.loads(out)
        self.assertFalse(receipt["ok"])
        self.assertEqual((receipt["commit_failed_count"], receipt["manual_review_count"]), (1, 3))
        self.assertIn("手指重叠", Path(receipt["manual_review_md"]).read_text(encoding="utf-8"))
        queue = {it["job_id"]: it for it in guard.load_json_safe(Path(receipt["manual_review_json"]))["items"]}
        self.assertEqual(queue["manual"]["candidate_notes"], notes["candidate_notes"])
        self.assertEqual(queue["fail"]["defect_notes"], notes["defect_notes"])
        self.assertEqual(queue["commit_fail"]["commit_status"], "FAILED")
        self.assertIn("fixture error", queue["commit_fail"]["qc_reason"])
        self.assertEqual(queue["manual"]["selected_index"], 1)
        state = guard.load_json_safe(state_path)["jobs"]
        self.assertEqual(state["pass"]["sha256"], state["pass"]["candidates"][1]["sha256"])
        guard.atomic_write_json(result, {"items": {"pass": {"qc_status": "PASS", "pick_index": 2},
                                                 "fail": {"qc_status": "PASS", "pick_index": "invalid"}}})
        with patch.object(runner, "commit_adapter_output") as duplicate:
            rc, out, _ = _run_cli([*flags, "--apply-qc-result", str(result)])
            duplicate.assert_not_called()
        self.assertEqual(json.loads(out)["manual_review_count"], 3)
        self.assertEqual(guard.load_json_safe(state_path)["jobs"]["fail"]["qc_status"], "MANUAL_REVIEW")

    def test_extract_single_image_media_retains_first_candidate(self) -> None:
        payload = {
            "project_id": "test-project",
            "images": [
                {"media_name": "first", "local_path": "first.png"},
                {"media_name": "second", "local_path": "second.png"},
            ],
        }
        self.assertEqual(runner._extract_image_meta(payload), ("first", "test-project", "first.png"))

    def test_plan_dry_run_run_and_resume_skip(self) -> None:
        work_dir = self.root / "work_basic"
        jobs_json = self.root / "jobs_basic.json"
        ref_png = _make_pattern_png(self.root / "ref_basic.png", "a")
        jobs_json.write_text(json.dumps({
            "jobs": [
                {"job_id": "j1", "prompt": "a sunlit classroom", "model": "nano2"},
                {"job_id": "j2", "prompt": "same hero smiling", "model": "nano2", "refs": [str(ref_png)]},
            ]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli(["plan", "--work-dir", str(work_dir), "--jobs-file", str(jobs_json), "--count", "1", *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)

        rc, out_dry, err = _run_cli(["run", "--dry-run", *self._run_flags(work_dir)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        dry_data = json.loads(out_dry)
        self.assertEqual(dry_data["selected_count"], 2)
        for item in dry_data["jobs"]:
            args_list = item["gflow_args"]
            self.assertIn("-n", args_list)
            self.assertEqual(args_list[args_list.index("-n") + 1], "1")
            self.assertIn("--ui-mode", args_list)
            self.assertEqual(args_list[args_list.index("--ui-mode") + 1], "classic")

        rc, out_run, err = _run_cli(["run", *self._run_flags(work_dir)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        run_data = json.loads(out_run)
        self.assertEqual(run_data["completed"], 2)
        self.assertEqual(run_data["flow_project_id"], "proj_mock_001")

        state = json.loads((work_dir / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["flow_project_id"], "proj_mock_001")
        self.assertEqual(state["jobs"]["j1"]["status"], "DONE")
        self.assertEqual(state["jobs"]["j2"]["status"], "DONE")
        self.assertTrue(Path(state["jobs"]["j1"]["out_file"]).is_file())
        self.assertEqual(len(_read_mock_calls(self.mock_log)), 2)

        # 再次 run：断点跳过已 DONE，不再调用 mock
        rc, out_again, err = _run_cli(["run", *self._run_flags(work_dir)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        self.assertEqual(len(_read_mock_calls(self.mock_log)), 2, msg=out_again)

    def test_model_quota_strict_and_downgrade_to_nano2(self) -> None:
        self.mock_cfg.write_text(json.dumps({
            "by_model": {
                "nano-pro": {"mode": "model_quota", "exit_code": 4, "stderr": "daily quota exceeded"},
                "nano2": {"mode": "ok", "project_id": "proj_quota_01"},
            }
        }, ensure_ascii=False), encoding="utf-8")

        # 1) strict 策略：nano-pro 返回 46、记 QUOTA_DEFERRED、隔离 nano_pro；同计划中 nano2 仍可出图
        work_strict = self.root / "work_strict"
        jobs_strict = self.root / "jobs_strict.json"
        jobs_strict.write_text(json.dumps({
            "jobs": [
                {"job_id": "p1", "prompt": "hero portrait", "model": "nano-pro", "fallback_policy": "strict"},
                {"job_id": "n1", "prompt": "forest background", "model": "nano2", "fallback_policy": "strict"},
            ]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli(["plan", "--work-dir", str(work_strict), "--jobs-file", str(jobs_strict), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)

        rc, _, err = _run_cli(["run", *self._run_flags(work_strict)])
        self.assertEqual(rc, guard.EXIT_MODEL_QUOTA, msg=err)
        st_strict = json.loads((work_strict / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st_strict["jobs"]["p1"]["status"], "QUOTA_DEFERRED")

        summary_after = guard.TrafficGovernor(self.ledger).summarize_image(guard.TrafficPolicy())
        self.assertIn("nano_pro", summary_after["model_breakers"])

        # 续跑同一 strict 计划：p1 被零调用跳过延后，n1 (nano2) 顺利出图
        calls_before = len(_read_mock_calls(self.mock_log))
        rc, out_cont, err = _run_cli(["run", *self._run_flags(work_strict)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        self.assertEqual(json.loads(out_cont)["completed"], 1)
        calls_after = _read_mock_calls(self.mock_log)
        self.assertEqual(len(calls_after), calls_before + 1)
        self.assertIn("nano2", calls_after[-1])
        st_strict2 = json.loads((work_strict / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st_strict2["jobs"]["n1"]["status"], "DONE")

        # 2) downgrade_to_nano2 策略：nano_pro 已隔离时零请求浪费直接降级 nano2
        work_dg = self.root / "work_downgrade"
        jobs_dg = self.root / "jobs_dg.json"
        jobs_dg.write_text(json.dumps({
            "jobs": [
                {"job_id": "d1", "prompt": "city skyline", "model": "nano-pro", "fallback_policy": "downgrade_to_nano2"},
            ]
        }, ensure_ascii=False), encoding="utf-8")
        rc, _, err = _run_cli(["plan", "--work-dir", str(work_dg), "--jobs-file", str(jobs_dg), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)

        calls_before_dg = len(_read_mock_calls(self.mock_log))
        rc, out_dg, err = _run_cli(["run", *self._run_flags(work_dg)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        self.assertEqual(json.loads(out_dg)["completed"], 1)
        calls_after_dg = _read_mock_calls(self.mock_log)
        # 仅发生 1 次调用，且模型直接为 nano2（未浪费 nano-pro 请求）
        self.assertEqual(len(calls_after_dg), calls_before_dg + 1)
        self.assertEqual(calls_after_dg[-1][calls_after_dg[-1].index("--model") + 1], "nano2")
        st_dg = json.loads((work_dg / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st_dg["jobs"]["d1"]["status"], "DONE")
        self.assertEqual(st_dg["jobs"]["d1"]["model"], "nano2")

    def test_nano3_aliases_ref_cap_pool_and_auto_fallback(self) -> None:
        # 1) 别名、默认模型、14 张参考图上限与独立配额池 nano3_1k
        for alias in ("", "nano3", "nano-3", "nano-banana-3", "beluga_thinking_med", "paper_volcano"):
            self.assertEqual(guard.normalize_image_model(alias), "nano3")
        self.assertEqual(guard.image_ref_cap("nano3"), 14)
        self.assertEqual(guard.image_ref_cap("nano2"), 10)
        self.assertEqual(guard.image_ref_cap("nano2-lite"), 3)
        self.assertEqual(guard.image_quota_pool("image_t2i", "nano3"), "nano3_1k")

        # 2) 默认 plan 使用 nano3，且 14 张参考图放行、15 张被静态校验拦截
        refs15 = [_make_pattern_png(self.root / f"n3_ref_{i:02d}.png", f"p{i}") for i in range(15)]
        work_ok14 = self.root / "work_n3_14"
        jobs_ok14 = self.root / "jobs_n3_14.json"
        jobs_ok14.write_text(json.dumps({
            "jobs": [{"job_id": "r14", "prompt": "multi ref hero", "refs": [str(p) for p in refs15[:14]]}]
        }, ensure_ascii=False), encoding="utf-8")
        rc, _, err = _run_cli(["plan", "--work-dir", str(work_ok14), "--jobs-file", str(jobs_ok14), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        plan14 = json.loads((work_ok14 / "flow_image_plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan14["jobs"][0]["model"], "nano3")

        work_bad15 = self.root / "work_n3_15"
        jobs_bad15 = self.root / "jobs_n3_15.json"
        jobs_bad15.write_text(json.dumps({
            "jobs": [{"job_id": "r15", "prompt": "too many refs", "refs": [str(p) for p in refs15]}]
        }, ensure_ascii=False), encoding="utf-8")
        rc, _, _ = _run_cli(["plan", "--work-dir", str(work_bad15), "--jobs-file", str(jobs_bad15), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_VALIDATION_ERROR)

        # 3) nano3_1k 触顶隔离后：auto 下 hero 严守 nano3 挂起，normal 自动降级 nano2
        self.mock_cfg.write_text(json.dumps({
            "by_model": {
                "nano3": {"mode": "model_quota", "exit_code": 4, "stderr": "PER_MODEL_DAILY_QUOTA_REACHED"},
                "nano2": {"mode": "ok", "project_id": "proj_n3_fb"},
            }
        }, ensure_ascii=False), encoding="utf-8")
        work_fb = self.root / "work_n3_fb"
        jobs_fb = self.root / "jobs_n3_fb.json"
        jobs_fb.write_text(json.dumps({
            "jobs": [
                {"job_id": "h1", "prompt": "hero character card", "priority": "hero", "fallback_policy": "auto"},
                {"job_id": "s1", "prompt": "normal establishing shot", "priority": "normal", "fallback_policy": "auto"},
            ]
        }, ensure_ascii=False), encoding="utf-8")
        rc, _, err = _run_cli(["plan", "--work-dir", str(work_fb), "--jobs-file", str(jobs_fb), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)

        # 首次跑 h1 触发 nano3_1k 配额隔离并停机
        rc, _, err = _run_cli(["run", *self._run_flags(work_fb)])
        self.assertEqual(rc, guard.EXIT_MODEL_QUOTA, msg=err)
        summary = guard.TrafficGovernor(self.ledger).summarize_image(guard.TrafficPolicy())
        self.assertIn("nano3_1k", summary["model_breakers"])
        self.assertEqual(summary["pools"]["nano3_1k"]["cap"], 560)

        # 续跑：hero h1 继续守 nano3 挂起，normal s1 零浪费自动切 nano2 完成
        calls_before = len(_read_mock_calls(self.mock_log))
        rc, out_fb, err = _run_cli(["run", *self._run_flags(work_fb)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        self.assertEqual(json.loads(out_fb)["completed"], 1)
        calls_after = _read_mock_calls(self.mock_log)
        self.assertEqual(len(calls_after), calls_before + 1)
        self.assertEqual(calls_after[-1][calls_after[-1].index("--model") + 1], "nano2")
        st_fb = json.loads((work_fb / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st_fb["jobs"]["h1"]["status"], "QUOTA_DEFERRED")
        self.assertEqual(st_fb["jobs"]["s1"]["status"], "DONE")
        self.assertEqual(st_fb["jobs"]["s1"]["model"], "nano2")

    def test_same_image_bug_e2e_intercept(self) -> None:
        self.mock_cfg.write_text(json.dumps({"mode": "same_image"}), encoding="utf-8")
        ref = _make_pattern_png(self.root / "ref_si.png", "a")
        work_si = self.root / "work_si"
        jobs_si = self.root / "jobs_si.json"
        jobs_si.write_text(json.dumps({
            "jobs": [{"job_id": "si1", "prompt": "change background to night", "model": "nano2", "refs": [str(ref)]}]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli(["plan", "--work-dir", str(work_si), "--jobs-file", str(jobs_si), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)

        rc, _, err = _run_cli(["run", *self._run_flags(work_si)])
        self.assertEqual(rc, guard.EXIT_SAME_IMAGE, msg=err)
        st = json.loads((work_si / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st["jobs"]["si1"]["status"], "SAME_IMAGE_SUSPECT")

    def test_waf_403_breaker_blocks_and_reset_unlocks(self) -> None:
        self.mock_cfg.write_text(json.dumps({"mode": "waf_403", "exit_code": 10}), encoding="utf-8")
        work_waf = self.root / "work_waf"
        jobs_waf = self.root / "jobs_waf.json"
        jobs_waf.write_text(json.dumps({
            "jobs": [{"job_id": "w1", "prompt": "mountain sunrise", "model": "nano2"}]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli(["plan", "--work-dir", str(work_waf), "--jobs-file", str(jobs_waf), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)

        rc, _, err = _run_cli(["run", *self._run_flags(work_waf)])
        self.assertEqual(rc, guard.EXIT_AUTH_OR_CAPTCHA, msg=err)
        self.assertEqual(len(_read_mock_calls(self.mock_log)), 1)

        # 熔断期间再跑：零调用直接拦截
        rc, _, err = _run_cli(["run", *self._run_flags(work_waf)])
        self.assertEqual(rc, guard.EXIT_AUTH_OR_CAPTCHA, msg=err)
        self.assertEqual(len(_read_mock_calls(self.mock_log)), 1)

        rc, _, err = _run_cli(["reset-breaker", *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_AUTH_OR_CAPTCHA, msg=err)
        rc, _, err = _run_cli(["reset-breaker", "--force", *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        self.mock_cfg.write_text(json.dumps({"mode": "ok"}), encoding="utf-8")

        rc, _, err = _run_cli(["run", *self._run_flags(work_waf)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        self.assertEqual(len(_read_mock_calls(self.mock_log)), 2)

    def test_qc_prep_apply_and_4k_upscale(self) -> None:
        work_dir = self.root / "work_qc_up"
        jobs_json = self.root / "jobs_qc_up.json"
        jobs_json.write_text(json.dumps({
            "jobs": [
                {"job_id": "q1", "prompt": "lantern street", "model": "nano2"},
                {"job_id": "q2", "prompt": "rainy rooftop", "model": "nano2"},
            ]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli(["plan", "--work-dir", str(work_dir), "--jobs-file", str(jobs_json), "--count", "1", *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        rc, _, err = _run_cli(["run", *self._run_flags(work_dir)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)

        # qc-prep 生成接触表
        rc, out_qc, err = _run_cli(["qc-prep", "--work-dir", str(work_dir), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        qc_info = json.loads(out_qc)
        self.assertTrue(Path(qc_info["manifest_path"]).is_file())
        self.assertTrue(Path(qc_info["pages"][0]["contact_sheet"]).is_file())

        # --apply-qc-result 写回 PASS / REMEDY 并生成 remedy_jobs.json
        qc_res_file = self.root / "qc_result.json"
        qc_res_file.write_text(json.dumps({
            "items": {
                "q1": {"qc_status": "PASS", "reason": "", "remedy_prompt": ""},
                "q2": {"qc_status": "REMEDY", "reason": "extra hand", "remedy_prompt": "rainy rooftop clean hands"},
            }
        }, ensure_ascii=False), encoding="utf-8")

        rc, out_apply, err = _run_cli(["qc-prep", "--work-dir", str(work_dir), "--apply-qc-result", str(qc_res_file), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        apply_data = json.loads(out_apply)
        self.assertEqual(apply_data["remedy_count"], 1)
        remedy_path = Path(apply_data["remedy_jobs"])
        self.assertTrue(remedy_path.is_file())
        remedy_payload = json.loads(remedy_path.read_text(encoding="utf-8"))
        self.assertEqual(len(remedy_payload["jobs"]), 1)
        self.assertEqual(remedy_payload["jobs"][0]["job_id"], "q2_remedy1")

        # 确认单任务最多 1 次自动补绘：再次提交 REMEDY 不再生成新补绘任务
        rc, out_apply2, err = _run_cli(["qc-prep", "--work-dir", str(work_dir), "--apply-qc-result", str(qc_res_file), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        self.assertEqual(json.loads(out_apply2)["remedy_count"], 0)

        # upscale --scale 4k（仅 PASS 的 q1 参与放大，从 JSON 读取产物路径）
        calls_before_up = len(_read_mock_calls(self.mock_log))
        rc, out_up, err = _run_cli(["upscale", "--scale", "4k", *self._run_flags(work_dir)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        up_data = json.loads(out_up)
        self.assertEqual(up_data["upscaled"], 1)

        calls_after_up = _read_mock_calls(self.mock_log)
        self.assertEqual(len(calls_after_up), calls_before_up + 1)
        upscale_argv = calls_after_up[-1]
        self.assertEqual(upscale_argv[:2], ["image", "upscale"])
        self.assertIn("--json", upscale_argv)

        state = json.loads((work_dir / "flow_image_state.json").read_text(encoding="utf-8"))
        q1_st = state["jobs"]["q1"]
        self.assertTrue(Path(q1_st["backup_1k"]).name.endswith(".1k.png"))
        self.assertTrue(Path(q1_st["backup_1k"]).is_file())
        self.assertTrue(Path(q1_st["upscaled_file"]).name.endswith(".4k.png"))
        self.assertTrue(Path(q1_st["upscaled_file"]).is_file())
        self.assertIn("1k_vs_4k", q1_st["upscale_compare"])
        self.assertTrue(Path(q1_st["upscale_compare"]).is_file())

        ledger_data = json.loads(self.ledger.read_text(encoding="utf-8"))
        up_events = [e for e in ledger_data["events"] if e.get("action") == "image_upscale"]
        self.assertEqual(len(up_events), 1)
        self.assertEqual(up_events[0]["quota_pool"], "image_upscale_4k")
        self.assertEqual(up_events[0]["credits"], 0.0)

    def test_default_4x_one_waf_token_four_quota_units_and_pick_upscale(self) -> None:
        work_dir = self.root / "work_4x"
        jobs_json = self.root / "jobs_4x.json"
        jobs_json.write_text(json.dumps({
            "jobs": [
                {"job_id": "g1", "prompt": "a cyber fox in bamboo forest", "model": "nano2"},
                {"job_id": "g2", "prompt": "a wooden bridge at dusk", "model": "nano2"},
            ]
        }, ensure_ascii=False), encoding="utf-8")

        # 1) 不传 --count，默认 4x：plan 产出 count == 4，dry-run 传 -n 4
        rc, _, err = _run_cli(["plan", "--work-dir", str(work_dir), "--jobs-file", str(jobs_json), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        plan_data = json.loads((work_dir / "flow_image_plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan_data["jobs"][0]["count"], 4)
        self.assertEqual(plan_data["jobs"][1]["count"], 4)

        rc, out_dry, err = _run_cli(["run", "--dry-run", *self._run_flags(work_dir)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        dry_data = json.loads(out_dry)
        self.assertEqual(dry_data["selected_count"], 2)
        for item in dry_data["jobs"]:
            args_list = item["gflow_args"]
            self.assertIn("-n", args_list)
            self.assertEqual(args_list[args_list.index("-n") + 1], "4")

        # 2) run 单任务 g1：产出 4 张候选题图 + 自动生成 2x2 选优接触表 pick_grids/g1_pick_4x.png
        rc, out_run1, err = _run_cli(["run", "--jobs", "g1", *self._run_flags(work_dir)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        self.assertEqual(json.loads(out_run1)["completed"], 1)

        state = json.loads((work_dir / "flow_image_state.json").read_text(encoding="utf-8"))
        g1_st = state["jobs"]["g1"]
        self.assertEqual(g1_st["status"], "DONE")
        self.assertEqual(g1_st["count"], 4)
        self.assertEqual(len(g1_st["candidates"]), 4)
        for idx, cand in enumerate(g1_st["candidates"], start=1):
            lp = Path(cand["local_path"])
            self.assertTrue(lp.is_file(), msg=f"missing candidate {idx}: {lp}")
            self.assertEqual(lp.name, f"g1_{idx}.png")
            self.assertEqual(cand["media_id"], f"media_g1_{idx}")

        pick_grid = Path(g1_st["pick_grid"])
        self.assertEqual(pick_grid.parent.name, "pick_grids")
        self.assertEqual(pick_grid.name, "g1_pick_4x.png")
        self.assertTrue(pick_grid.is_file())

        # 3) 精确核验双记账：1 次 4x 提交仅耗 1 次生成提交令牌，而 nano2_shared 日额精确扣 4 张
        img_summary = guard.TrafficGovernor(self.ledger).summarize_image(guard.TrafficPolicy())
        self.assertEqual(img_summary["waf_window_tokens"], 1)
        self.assertEqual(img_summary["pools"]["nano2_shared"]["used"], 4)

        # 4) 验证 qc-prep --apply-qc-result 传入 pick_index=2 切换主图与 media_id，并精准放大第 2 张
        qc_res_file = self.root / "qc_pick2.json"
        qc_res_file.write_text(json.dumps({
            "items": {
                "g1": {"qc_status": "PASS", "pick_index": 2, "reason": "pick #2", "remedy_prompt": ""}
            }
        }, ensure_ascii=False), encoding="utf-8")
        rc, out_apply, err = _run_cli(["qc-prep", "--work-dir", str(work_dir), "--apply-qc-result", str(qc_res_file), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        self.assertEqual(json.loads(out_apply)["updated"], 1)

        state_after_pick = json.loads((work_dir / "flow_image_state.json").read_text(encoding="utf-8"))
        g1_picked = state_after_pick["jobs"]["g1"]
        self.assertEqual(g1_picked["selected_index"], 2)
        self.assertEqual(g1_picked["media_id"], "media_g1_2")
        self.assertEqual(adapters.sha256_file(Path(g1_picked["out_file"])), g1_picked["candidates"][1]["sha256"])

        calls_before_up1 = len(_read_mock_calls(self.mock_log))
        rc, out_up1, err = _run_cli(["upscale", "--scale", "4k", "--jobs", "g1", *self._run_flags(work_dir)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        self.assertEqual(json.loads(out_up1)["upscaled"], 1)
        up1_argv = _read_mock_calls(self.mock_log)[calls_before_up1]
        self.assertEqual(up1_argv[:3], ["image", "upscale", "media_g1_2"])

        state_after_up1 = json.loads((work_dir / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertTrue(Path(state_after_up1["jobs"]["g1"]["upscaled_file"]).is_file())
        self.assertTrue(Path(state_after_up1["jobs"]["g1"]["upscale_compare"]).is_file())

        # 5) 验证 upscale --scale 4k --pick 2 直接选中第 2 张 media_id 发起 4K 放大并生成对比图
        rc, out_run2, err = _run_cli(["run", "--jobs", "g2", *self._run_flags(work_dir)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        self.assertEqual(json.loads(out_run2)["completed"], 1)

        calls_before_up2 = len(_read_mock_calls(self.mock_log))
        rc, out_up2, err = _run_cli([
            "upscale", "--scale", "4k", "--pick", "2", "--jobs", "g2", "--skip-qc-check", *self._run_flags(work_dir)
        ])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        self.assertEqual(json.loads(out_up2)["upscaled"], 1)
        up2_argv = _read_mock_calls(self.mock_log)[calls_before_up2]
        self.assertEqual(up2_argv[:3], ["image", "upscale", "media_g2_2"])

        state_after_up2 = json.loads((work_dir / "flow_image_state.json").read_text(encoding="utf-8"))
        g2_up = state_after_up2["jobs"]["g2"]
        self.assertEqual(g2_up["selected_index"], 2)
        self.assertEqual(g2_up["media_id"], "media_g2_2")
        self.assertTrue(Path(g2_up["upscaled_file"]).name.endswith(".4k.png"))
        self.assertTrue(Path(g2_up["upscaled_file"]).is_file())
        self.assertTrue(Path(g2_up["upscale_compare"]).is_file())

    def test_true_png_materialization_converts_jpeg_bytes(self) -> None:
        self.mock_cfg.write_text(json.dumps({"mode": "ok", "format": "jpeg"}), encoding="utf-8")
        work_dir = self.root / "work_png_mat"
        jobs_json = self.root / "jobs_png_mat.json"
        jobs_json.write_text(json.dumps({
            "jobs": [{"job_id": "j_jpg", "prompt": "sunlit bamboo courtyard", "model": "nano2"}]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli(["plan", "--work-dir", str(work_dir), "--jobs-file", str(jobs_json), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        rc, _, err = _run_cli(["run", *self._run_flags(work_dir)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)

        state = json.loads((work_dir / "flow_image_state.json").read_text(encoding="utf-8"))
        st_j = state["jobs"]["j_jpg"]
        out_png = Path(st_j["out_file"])
        self.assertTrue(out_png.is_file())
        self.assertTrue(out_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        with Image.open(out_png) as im:
            self.assertEqual(im.format, "PNG")
        first_sha = st_j["sha256"]

        cand2 = Path(st_j["candidates"][1]["local_path"])
        self.assertEqual(cand2.suffix.lower(), ".jpg")
        self.assertTrue(cand2.read_bytes().startswith(b"\xff\xd8\xff"))

        qc_res_file = self.root / "qc_pick2_jpg.json"
        qc_res_file.write_text(json.dumps({
            "items": {"j_jpg": {"qc_status": "PASS", "pick_index": 2, "reason": "pick #2", "remedy_prompt": ""}}
        }, ensure_ascii=False), encoding="utf-8")
        rc, _, err = _run_cli(["qc-prep", "--work-dir", str(work_dir), "--apply-qc-result", str(qc_res_file), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)

        state2 = json.loads((work_dir / "flow_image_state.json").read_text(encoding="utf-8"))
        st_j2 = state2["jobs"]["j_jpg"]
        self.assertEqual(st_j2["selected_index"], 2)
        self.assertNotEqual(st_j2["sha256"], first_sha)
        self.assertTrue(out_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        with Image.open(out_png) as im2:
            self.assertEqual(im2.format, "PNG")

    def test_cjk_font_contact_sheet_rendering(self) -> None:
        font = qc._load_ui_font(15)
        self.assertIsNotNone(font)
        p1 = _make_pattern_png(self.root / "cjk_1.png", "a", size=(256, 256))
        p2 = _make_pattern_png(self.root / "cjk_2.png", "b", size=(256, 256))
        p3 = _make_pattern_png(self.root / "cjk_3.png", "c", size=(256, 256))
        p4 = _make_pattern_png(self.root / "cjk_4.png", "d", size=(256, 256))
        p_big = _make_pattern_png(self.root / "cjk_big.png", "a", size=(512, 512))

        res = qc.build_qc_contact_sheets([
            {
                "job_id": "第01镜_示例主角A实验室",
                "model": "nano2",
                "out_file": str(p1),
                "media_id": "m_cjk_1",
                "prompt": "中文提示词测试",
                "max_similarity": 0.05,
            }
        ], self.root / "qc_cjk", per_page=6)
        sheet_p = Path(res["pages"][0]["contact_sheet"])
        self.assertTrue(sheet_p.is_file())
        self.assertTrue(sheet_p.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        with Image.open(sheet_p) as im_s:
            self.assertEqual(im_s.format, "PNG")

        pick_p = self.root / "pick_cjk.png"
        self.assertTrue(qc.build_pick_grid_sheet([p1, p2, p3, p4], pick_p, label="第01镜_示例主角A实验室"))
        self.assertTrue(pick_p.is_file())
        self.assertTrue(pick_p.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        with Image.open(pick_p) as im_p:
            self.assertEqual(im_p.format, "PNG")

        cmp_p = self.root / "cmp_cjk.png"
        self.assertTrue(qc.build_upscale_compare_sheet(p1, p_big, cmp_p, label="第01镜_示例主角A实验室"))
        self.assertTrue(cmp_p.is_file())
        self.assertTrue(cmp_p.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        with Image.open(cmp_p) as im_c:
            self.assertEqual(im_c.format, "PNG")

    def test_project_auto_rotation_every_n_jobs(self) -> None:
        self.mock_cfg.write_text(json.dumps({"mode": "ok", "project_id_from_name": True}), encoding="utf-8")
        work_dir = self.root / "work_rotate"
        jobs_json = self.root / "jobs_rotate.json"
        jobs_json.write_text(json.dumps({
            "jobs": [
                {"job_id": "r1", "prompt": "scene one", "model": "nano2"},
                {"job_id": "r2", "prompt": "scene two", "model": "nano2"},
                {"job_id": "r3", "prompt": "scene three", "model": "nano2"},
            ]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli(["plan", "--work-dir", str(work_dir), "--jobs-file", str(jobs_json), "--count", "1", *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        rc, out_run, err = _run_cli([
            "run", "--project-rotate-every", "2", "--project-name", "ep01_test", *self._run_flags(work_dir)
        ])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        self.assertEqual(json.loads(out_run)["completed"], 3)

        calls = _read_mock_calls(self.mock_log)
        self.assertEqual(len(calls), 3)
        self.assertNotIn("--project", calls[0])
        self.assertEqual(calls[0][calls[0].index("--project-name") + 1], "ep01_test")
        self.assertIn("--project", calls[1])
        self.assertEqual(calls[1][calls[1].index("--project") + 1], "proj_ep01_test")
        self.assertNotIn("--project", calls[2])
        self.assertEqual(calls[2][calls[2].index("--project-name") + 1], "ep01_test_p2")

        state = json.loads((work_dir / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["jobs"]["r1"]["project_id"], "proj_ep01_test")
        self.assertEqual(state["jobs"]["r2"]["project_id"], "proj_ep01_test")
        self.assertEqual(state["jobs"]["r3"]["project_id"], "proj_ep01_test_p2")
        self.assertEqual(state["flow_project_id"], "proj_ep01_test_p2")
        self.assertEqual(state["flow_project_count"], 1)
        self.assertEqual(len(state["flow_project_history"]), 1)
        self.assertEqual(state["flow_project_history"][0]["project_id"], "proj_ep01_test")
        self.assertEqual(state["flow_project_history"][0]["count"], 2)

    def test_dual_pool_auto_routing_hero_vs_normal(self) -> None:
        self.mock_cfg.write_text(json.dumps({
            "by_model": {
                "nano-pro": {"mode": "model_quota", "exit_code": 4, "stderr": "daily quota exceeded"},
                "nano2": {"mode": "ok", "project_id": "proj_auto_01"},
            }
        }, ensure_ascii=False), encoding="utf-8")
        guard.TrafficGovernor(self.ledger).trip_model_breaker("nano_pro", "daily limit reached")

        work_dir = self.root / "work_auto"
        jobs_json = self.root / "jobs_auto.json"
        jobs_json.write_text(json.dumps({
            "jobs": [
                {"job_id": "hero_1", "prompt": "hero turnaround", "model": "nano-pro", "priority": "hero"},
                {"job_id": "shot_1", "prompt": "alley establishing shot", "model": "nano-pro", "priority": "normal"},
            ]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli([
            "plan", "--work-dir", str(work_dir), "--jobs-file", str(jobs_json), "--fallback-policy", "auto", *self._base_flags()
        ])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        rc, out_run, err = _run_cli(["run", *self._run_flags(work_dir)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        run_data = json.loads(out_run)
        self.assertEqual(run_data["completed"], 1)
        self.assertEqual(run_data["quota_deferred"], 1)

        calls = _read_mock_calls(self.mock_log)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][calls[0].index("--model") + 1], "nano2")

        state = json.loads((work_dir / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["jobs"]["hero_1"]["status"], "QUOTA_DEFERRED")
        self.assertEqual(state["jobs"]["hero_1"]["model"], "nano-pro")
        self.assertEqual(state["jobs"]["shot_1"]["status"], "DONE")
        self.assertEqual(state["jobs"]["shot_1"]["model"], "nano2")

    def test_backward_compatibility_video_scripts(self) -> None:
        mod_builder = importlib.import_module("flow_plan_builder")
        mod_runner = importlib.import_module("flow_runner")
        self.assertTrue(hasattr(mod_builder, "build_flow_plan"))
        self.assertTrue(hasattr(mod_runner, "main"))

        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "flow_runner.py"), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_warm_session_ipc_end_to_end_multi_job_single_worker(self) -> None:
        from unittest import mock

        work_dir = self.root / "work_warm"
        jobs_json = self.root / "jobs_warm.json"
        jobs_json.write_text(json.dumps({
            "jobs": [
                {"job_id": "w1", "prompt": "warm shot 1", "model": "nano2"},
                {"job_id": "w2", "prompt": "warm shot 2", "model": "nano2"},
                {"job_id": "w3", "prompt": "warm shot 3", "model": "nano2"},
            ]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli(["plan", "--work-dir", str(work_dir), "--jobs-file", str(jobs_json), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)

        rc, out_dry, err = _run_cli([
            "run", "--dry-run", "--worker-mock-ipc", "--session-mode", "warm", *self._run_flags(work_dir)
        ])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        dry_data = json.loads(out_dry)
        self.assertEqual(dry_data["session_mode"], "warm")
        self.assertIn("effective_max_recaptcha_10m", dry_data)
        self.assertEqual(dry_data["project_rotate_tiles"], 0)
        self.assertEqual(dry_data["daily_heat_rest_every"], 0)

        init_calls: list[dict[str, Any]] = []
        close_calls = 0
        orig_cls = runner.WarmSessionClient

        class SpyWarmSessionClient(orig_cls):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                init_calls.append({"args": args, "kwargs": kwargs})
                super().__init__(*args, **kwargs)

            def close(self) -> None:
                nonlocal close_calls
                if not self._closed:
                    close_calls += 1
                super().close()

        with mock.patch.object(runner, "WarmSessionClient", SpyWarmSessionClient):
            rc, out_run, err = _run_cli([
                "run", "--worker-mock-ipc", "--session-mode", "warm", *self._run_flags(work_dir)
            ])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        run_data = json.loads(out_run)
        self.assertEqual(run_data["completed"], 3)
        self.assertEqual(run_data["session_mode"], "warm")
        self.assertEqual(run_data["flow_project_id"], "proj_mock_worker_001")
        self.assertEqual(run_data["flow_project_tiles"], 12)
        self.assertEqual(len(init_calls), 1)
        self.assertEqual(close_calls, 1)

        state = json.loads((work_dir / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["session_mode"], "warm")
        self.assertEqual(state["flow_project_tiles"], 12)
        for jid in ("w1", "w2", "w3"):
            self.assertEqual(state["jobs"][jid]["status"], "DONE")
            self.assertEqual(state["jobs"][jid]["project_id"], "proj_mock_worker_001")
            self.assertTrue(Path(state["jobs"][jid]["out_file"]).is_file())

        md_text = (work_dir / "flow_image_progress.md").read_text(encoding="utf-8")
        self.assertIn("session_mode=warm", md_text)
        self.assertIn("flow_project_tiles=12", md_text)
        self.assertIn("daily_image_submits=3 (heat_rest=off)", md_text)
        self.assertIn("effective_max_recaptcha_per_window=", md_text)

    def test_auto_image_daemon_reuses_pid_for_two_waves_and_both_upscales(self) -> None:
        from unittest.mock import patch
        from flow_runner import probe_video_daemon, stop_video_daemon

        work = self.root / "shared_image"
        state_file = self.root / "daemon.json"
        jobs = self.root / "shared_jobs.json"
        jobs.write_text(json.dumps({"jobs": [
            {"job_id": "first", "prompt": "first", "count": 1},
            {"job_id": "second", "prompt": "second", "count": 1},
            {"job_id": "denied", "prompt": "denied", "count": 1},
        ]}), encoding="utf-8")
        rc, _, err = _run_cli(["plan", "--work-dir", str(work), "--jobs-file", str(jobs),
                               "--batch-size", "1", *self._base_flags()])
        self.assertEqual(rc, 0, err)
        common = [
            *self._run_flags(work), "--worker-mock-ipc", "--daemon-state-file", str(state_file),
            "--profile", "shared", "--max-chrome-launches-15m", "1", "--page-max-mints", "1",
        ]
        gov = guard.TrafficGovernor(self.ledger)
        try:
            with patch.object(runner, "_run_gflow", side_effect=AssertionError("cold subprocess requested")):
                rc, out, err = _run_cli(["run", *common, "--wave", "1"])
                self.assertEqual(rc, 0, err)
                self.assertEqual(json.loads(out)["session_mode"], "daemon")
                initial = probe_video_daemon(state_file, governor=gov)
                self.assertEqual(set(initial["capabilities"]), {
                    "generate_image", "upscale_image", "create_character", "generate_video", "upscale_video",
                })
                rc, _, err = _run_cli(["run", *common, "--wave", "2"])
                self.assertEqual(rc, 0, err)
                for scale, job in (("2k", "first"), ("4k", "second")):
                    rc, _, err = _run_cli(["upscale", *common, "--scale", scale, "--jobs", job])
                    self.assertEqual(rc, 0, err)
                final = probe_video_daemon(state_file, governor=gov)
                self.assertEqual((final["pid"], final["jobs_run"]), (initial["pid"], 4))
                self.assertEqual(gov.summarize_image(guard.TrafficPolicy())["chrome_launches_day"], 1)
                events = [e for e in gov.load()["events"] if e["action"] != "chrome_launch"]
                self.assertEqual([e["session_mode"] for e in events], ["daemon_init"] + ["daemon_reused"] * 3)
                self.assertEqual([e["chrome_launch"] for e in events], [True, False, False, False])
                self.assertEqual([e["action"] for e in events], ["image_t2i"] * 2 + ["image_upscale"] * 2)

                plan_path = work / "flow_image_plan.json"
                plan = json.loads(plan_path.read_text(encoding="utf-8"))
                plan["jobs"][-1]["mock_behavior"] = "waf"
                plan_path.write_text(json.dumps(plan), encoding="utf-8")
                rc, _, err = _run_cli(["run", *common, "--wave", "3"])
                self.assertEqual(rc, guard.EXIT_AUTH_OR_CAPTCHA, err)
                self.assertFalse(state_file.exists())
                self.assertTrue(gov.summarize_image(guard.TrafficPolicy())["breaker_open"])
        finally:
            stop_video_daemon(state_file)

    def test_image_stdio_warm_upscale_preserves_response_and_rotation(self) -> None:
        worker_script = SCRIPTS_DIR / "flow_session_worker.py"
        with runner.WarmSessionClient(
            sys.executable, worker_script, mock_ipc=True, out_dir=self.root,
            ledger_path=self.ledger, page_max_mints=1,
        ) as client:
            first = client.generate({"job_id": "one", "prompt": "still life", "count": 1})
            self.assertTrue(first["is_first_job_in_session"])
            second = client.upscale_image({
                "job_id": "two", "scale": "4k", "media_id": first["media_ids"][0],
                "project_id": first["project_id"],
            })
            self.assertTrue(second["ok"])
            self.assertEqual(second["jobs_run"], 2)
            self.assertTrue(second["page_rotated"])
            self.assertTrue(second["request_sent"])
            self.assertTrue(Path(second["out_path"]).is_file())

    def test_real_gflow_image_run_and_upscale_fail_closed(self) -> None:
        from unittest.mock import patch

        work = self.root / "fail_closed"
        jobs = self.root / "fail_closed_jobs.json"
        jobs.write_text(json.dumps({"jobs": [{"job_id": "j", "prompt": "placeholder"}]}), encoding="utf-8")
        rc, _, err = _run_cli(["plan", "--work-dir", str(work), "--jobs-file", str(jobs), *self._base_flags()])
        self.assertEqual(rc, 0, err)
        rc, _, err = _run_cli(["run", *self._run_flags(work)])
        self.assertEqual(rc, 0, err)
        real = self.root / "gflow.exe"
        real.touch()
        common = [*self._run_flags(work), "--gflow-bin", str(real), "--daemon-state-file", str(self.root / "none.json")]
        with patch.object(runner, "_run_gflow", side_effect=AssertionError("production cold subprocess")), \
             patch("flow_runner._worker_python", return_value=None), \
             patch("flow_runner.subprocess.Popen", side_effect=AssertionError("browser worker spawned")):
            for command in (["run", "--force"], ["upscale", "--scale", "2k"]):
                for mode in ("cold", "warm", "auto", "daemon"):
                    with self.subTest(command=command[0], mode=mode):
                        rc, _, err = _run_cli([*command, *common, "--session-mode", mode])
                        self.assertEqual(rc, guard.EXIT_HARD_BLOCK, err)
                        self.assertIn("已禁用冷启模式" if mode == "cold" else "--gflow-python", err)

    def test_start_to_start_pacing_subtracts_elapsed_and_respects_finish_floor(self) -> None:
        self.assertEqual(runner._calc_gap_sleep({}, 0.0, is_first_in_run=True), 0.0)
        self.assertEqual(runner._calc_gap_sleep({}, 12.5, is_first_in_run=True), 12.5)

        t0 = 10000.0
        # 0) 跨进程首条任务 (is_first_in_run=True) 若账本已有近期提交，依然强制执行 S2S 与 F2S 保护
        summary_cross_proc = {
            "recent_waf_recovery": False,
            "is_peak_hours": False,
            "apply_peak_slowdown": False,
            "effective_s2s_gap_sec": 60.0,
            "effective_min_gap_sec": 35.0,
            "last_submit_ts": t0,
            "last_ts": t0 + 10.0,
        }
        gap_cross = runner._calc_gap_sleep(summary_cross_proc, 0.0, is_first_in_run=True, now_ts=t0 + 12.0)
        self.assertGreaterEqual(gap_cross, 48.0)

        # 1) 常规非高峰：50s 前开始、40s 前完成 -> s2s 剩余 [10, 30]，finish floor 已满足
        summary_s2s = {
            "recent_waf_recovery": False,
            "is_peak_hours": False,
            "effective_s2s_gap_sec": 60.0,
            "effective_min_gap_sec": 35.0,
            "last_submit_ts": t0,
            "last_ts": t0 + 10.0,
        }
        for _ in range(10):
            gap = runner._calc_gap_sleep(summary_s2s, 0.0, is_first_in_run=False, now_ts=t0 + 50.0)
            self.assertGreaterEqual(gap, 10.0)
            self.assertLessEqual(gap, 30.0)

        # 2) 超慢生成（80s 才完成）：85s 后开始 -> s2s 已满，但距 finish 仅 5s，需受 Finish-to-Start 底线 [15-5, 22-5] = [10, 17] 保护
        summary_floor = {
            "recent_waf_recovery": False,
            "is_peak_hours": False,
            "effective_s2s_gap_sec": 60.0,
            "effective_min_gap_sec": 35.0,
            "last_submit_ts": t0,
            "last_ts": t0 + 80.0,
        }
        for _ in range(10):
            gap_f = runner._calc_gap_sleep(summary_floor, 0.0, is_first_in_run=False, now_ts=t0 + 85.0)
            self.assertGreaterEqual(gap_f, 10.0)
            self.assertLessEqual(gap_f, 17.0)

        # 3) 显式开启高峰降速与 WAF 恢复期分别拉宽至 [75, 105] 与 [80, 110]
        summary_peak = {
            "recent_waf_recovery": False,
            "is_peak_hours": True,
            "apply_peak_slowdown": True,
            "effective_s2s_gap_sec": 75.0,
            "last_submit_ts": t0,
            "last_ts": t0 + 5.0,
        }
        gap_p = runner._calc_gap_sleep(summary_peak, 0.0, is_first_in_run=False, now_ts=t0 + 10.0)
        self.assertGreaterEqual(gap_p, 65.0)
        self.assertLessEqual(gap_p, 95.0)

        summary_rec = {
            "recent_waf_recovery": True,
            "is_peak_hours": False,
            "effective_s2s_gap_sec": 80.0,
            "last_submit_ts": t0,
            "last_ts": t0 + 5.0,
        }
        gap_r = runner._calc_gap_sleep(summary_rec, 0.0, is_first_in_run=False, now_ts=t0 + 10.0)
        self.assertGreaterEqual(gap_r, 70.0)
        self.assertLessEqual(gap_r, 100.0)

    def test_tile_based_project_rotation_at_4x(self) -> None:
        self.mock_cfg.write_text(json.dumps({"mode": "ok", "project_id_from_name": True}), encoding="utf-8")
        work_dir = self.root / "work_rotate_tiles"
        jobs_json = self.root / "jobs_rotate_tiles.json"
        jobs_json.write_text(json.dumps({
            "jobs": [
                {"job_id": "t1", "prompt": "tile batch 1", "model": "nano2"},
                {"job_id": "t2", "prompt": "tile batch 2", "model": "nano2"},
                {"job_id": "t3", "prompt": "tile batch 3", "model": "nano2"},
            ]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli(["plan", "--work-dir", str(work_dir), "--jobs-file", str(jobs_json), "--count", "4", *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)

        rc, out_run, err = _run_cli([
            "run", "--project-rotate-tiles", "8", "--project-name", "ep_tiles", *self._run_flags(work_dir)
        ])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        run_data = json.loads(out_run)
        self.assertEqual(run_data["completed"], 3)
        self.assertEqual(run_data["flow_project_tiles"], 4)

        calls = _read_mock_calls(self.mock_log)
        self.assertEqual(len(calls), 3)
        self.assertNotIn("--project", calls[0])
        self.assertEqual(calls[0][calls[0].index("--project-name") + 1], "ep_tiles")
        self.assertIn("--project", calls[1])
        self.assertEqual(calls[1][calls[1].index("--project") + 1], "proj_ep_tiles")
        self.assertNotIn("--project", calls[2])
        self.assertEqual(calls[2][calls[2].index("--project-name") + 1], "ep_tiles_p2")

        state = json.loads((work_dir / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["flow_project_id"], "proj_ep_tiles_p2")
        self.assertEqual(state["flow_project_count"], 1)
        self.assertEqual(state["flow_project_tiles"], 4)
        self.assertEqual(len(state["flow_project_history"]), 1)
        self.assertEqual(state["flow_project_history"][0]["tiles"], 8)
        self.assertEqual(state["flow_project_history"][0]["count"], 2)

    def test_local_pre_submit_failure_costs_zero_waf_tokens(self) -> None:
        self.mock_cfg.write_text(json.dumps({
            "mode": "hard_error",
            "exit_code": 11,
            "stderr": "ProfileLockedError: profile directory is in use",
        }), encoding="utf-8")
        work_dir = self.root / "work_local_err"
        jobs_json = self.root / "jobs_local_err.json"
        jobs_json.write_text(json.dumps({
            "jobs": [{"job_id": "le1", "prompt": "sunny park", "model": "nano2"}]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli(["plan", "--work-dir", str(work_dir), "--jobs-file", str(jobs_json), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)

        rc, _, err = _run_cli(["run", *self._run_flags(work_dir)])
        self.assertEqual(rc, guard.EXIT_HARD_BLOCK, msg=err)

        ledger_data = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertEqual(len(ledger_data["events"]), 1)
        self.assertEqual(ledger_data["events"][0]["exit_code"], 11)
        self.assertEqual(ledger_data["events"][0]["recaptcha_tokens"], 0)

        summary = guard.TrafficGovernor(self.ledger).summarize_image(guard.TrafficPolicy())
        self.assertEqual(summary["waf_window_tokens"], 0)
        self.assertEqual(summary["last_submit_ts"], 0.0)
        self.assertEqual(summary["min_gap_wait_sec"], 0.0)
        self.assertEqual(summary["daily_image_submits"], 0)

    def test_4x_same_image_partial_filter_vs_majority_halt(self) -> None:
        ref = _make_pattern_png(self.root / "ref_partial.png", "b")

        # 1) 1/4 坏图（第 1 张中招）：自动过滤留 3 好图并继续，用第 2 张作为主图、3x 拼图正常生成
        self.mock_cfg.write_text(json.dumps({"mode": "partial_same_image", "bad_indices": [1]}), encoding="utf-8")
        work_partial = self.root / "work_si_partial"
        jobs_partial = self.root / "jobs_si_partial.json"
        jobs_partial.write_text(json.dumps({
            "jobs": [{"job_id": "sp1", "prompt": "turn into oil painting", "model": "nano2", "refs": [str(ref)]}]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli(["plan", "--work-dir", str(work_partial), "--jobs-file", str(jobs_partial), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        rc, out_p, err = _run_cli(["run", *self._run_flags(work_partial)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        self.assertEqual(json.loads(out_p)["completed"], 1)

        st_p = json.loads((work_partial / "flow_image_state.json").read_text(encoding="utf-8"))
        sp1 = st_p["jobs"]["sp1"]
        self.assertEqual(sp1["status"], "DONE")
        self.assertEqual(sp1["count"], 3)
        self.assertEqual(len(sp1["candidates"]), 3)
        self.assertEqual(len(sp1["same_image_filtered"]), 1)
        self.assertEqual(sp1["same_image_filtered"][0]["index"], 1)
        self.assertEqual(sp1["selected_index"], 2)
        self.assertNotEqual(adapters.sha256_file(Path(sp1["out_file"])), adapters.sha256_file(ref))
        self.assertTrue(Path(sp1["pick_grid"]).is_file())
        self.assertIn("pick_3x.png", sp1["pick_grid"])

        # 同步验证 build_pick_grid_sheet 直接接收 2 张图也能正常生成
        pick_2x = self.root / "pick_2x_test.png"
        self.assertTrue(qc.build_pick_grid_sheet([Path(c["local_path"]) for c in sp1["candidates"][:2]], pick_2x, label="2x"))
        self.assertTrue(pick_2x.is_file())

        # 2) 3/4 坏图：多数中招，判定真 Same Image Bug 并以 EXIT_SAME_IMAGE (49) 停机
        self.mock_cfg.write_text(json.dumps({"mode": "partial_same_image", "bad_indices": [1, 2, 3]}), encoding="utf-8")
        work_maj = self.root / "work_si_maj"
        jobs_maj = self.root / "jobs_si_maj.json"
        jobs_maj.write_text(json.dumps({
            "jobs": [{"job_id": "sm1", "prompt": "turn into watercolor", "model": "nano2", "refs": [str(ref)]}]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli(["plan", "--work-dir", str(work_maj), "--jobs-file", str(jobs_maj), *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        rc, _, err = _run_cli(["run", *self._run_flags(work_maj)])
        self.assertEqual(rc, guard.EXIT_SAME_IMAGE, msg=err)

        st_m = json.loads((work_maj / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st_m["jobs"]["sm1"]["status"], "SAME_IMAGE_SUSPECT")
        self.assertEqual(len(st_m["jobs"]["sm1"]["same_image_filtered"]), 3)

    def test_peak_recovery_clamp_and_daily_heat_rest_due(self) -> None:
        non_peak_ts = datetime(2026, 11, 26, 10, 0, tzinfo=timezone.utc).timestamp()
        peak_ts = datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc).timestamp()

        # 1) 非高峰 max_recaptcha_per_window=10 放行至 10；传 15 硬截断至 10
        gov_10 = guard.TrafficGovernor(self.root / "ledger_cap10.json")
        s10 = gov_10.summarize_image(guard.TrafficPolicy(max_recaptcha_per_window=10), current_ts=non_peak_ts)
        self.assertEqual(s10["effective_max_recaptcha_per_window"], 10)
        s15 = gov_10.summarize_image(guard.TrafficPolicy(max_recaptcha_per_window=15), current_ts=non_peak_ts)
        self.assertEqual(s15["effective_max_recaptcha_per_window"], 10)

        # 2) 高峰期默认不压低付费号 WAF 窗口（仍为 10）；仅显式 apply_peak_slowdown=True 时压回 6
        s_peak_default = gov_10.summarize_image(guard.TrafficPolicy(max_recaptcha_per_window=10), current_ts=peak_ts)
        self.assertEqual(s_peak_default["effective_max_recaptcha_per_window"], 10)
        s_peak = gov_10.summarize_image(
            guard.TrafficPolicy(max_recaptcha_per_window=10, apply_peak_slowdown=True),
            current_ts=peak_ts,
        )
        self.assertEqual(s_peak["effective_max_recaptcha_per_window"], 6)

        # 3) WAF 恢复期在非高峰同样压回 6
        gov_rec = guard.TrafficGovernor(self.root / "ledger_rec.json")
        gov_rec.trip_breaker("WAF 403", requires_manual_reset=True, is_waf=True)
        gov_rec.reset_breaker(force=True)
        dt_now_rec = datetime.now(timezone.utc)
        dt_non_peak = dt_now_rec.replace(hour=18 if 14 <= dt_now_rec.hour < 17 else dt_now_rec.hour)
        non_peak_rec_ts = dt_non_peak.timestamp()
        if dt_non_peak.hour != dt_now_rec.hour:
            d_rec = gov_rec.load()
            d_rec["last_waf_ts"] = non_peak_rec_ts - 60.0
            d_rec["last_waf_cooldown_until_ts"] = non_peak_rec_ts + 2700.0
            gov_rec.save(d_rec)
        s_rec = gov_rec.summarize_image(guard.TrafficPolicy(max_recaptcha_per_window=10), current_ts=non_peak_rec_ts)
        self.assertTrue(s_rec["recent_waf_recovery"])
        self.assertEqual(s_rec["effective_max_recaptcha_per_window"], 6)

        # 4) 日内累计 80 次触发 heat_rest_due=True，record_heat_rest() 后清零
        heat_ledger = self.root / "ledger_heat.json"
        gov_heat = guard.TrafficGovernor(heat_ledger)
        now_t = guard.now_ts()
        events = [
            {
                "ts": now_t - 3600 + i * 10,
                "submit_start_ts": now_t - 3600 + i * 10,
                "iso": guard.iso_now(now_t - 3600 + i * 10),
                "action": "image_t2i",
                "episode": "ep_heat",
                "segment": f"h_{i}",
                "credits": 0.0,
                "outcome": "OK",
                "exit_code": 0,
                "recaptcha_tokens": 1,
                "quota_units": 4,
                "model": "nano2",
                "quota_pool": "nano2_shared",
            }
            for i in range(80)
        ]
        gov_heat.save({"version": 2, "breaker": {}, "model_breakers": {}, "last_waf_ts": 0.0, "last_heat_rest_ts": 0.0, "events": events})

        pol_heat = guard.TrafficPolicy(image_daily_heat_rest_every=80)
        s_heat = gov_heat.summarize_image(pol_heat, current_ts=now_t)
        self.assertEqual(s_heat["daily_image_submits"], 80)
        self.assertTrue(s_heat["heat_rest_due"])

        gov_heat.record_heat_rest(current_ts=now_t)
        s_after = gov_heat.summarize_image(pol_heat, current_ts=now_t + 1.0)
        self.assertFalse(s_after["heat_rest_due"])

    def test_tiered_hero_4x_normal_1x_and_group_by_refs_plan(self) -> None:
        ref_a = _make_pattern_png(self.root / "ref_a.png", "a")
        ref_b = _make_pattern_png(self.root / "ref_b.png", "b")
        work_dir = self.root / "work_tiered"
        jobs_json = self.root / "jobs_tiered.json"
        jobs_json.write_text(json.dumps({
            "jobs": [
                {"job_id": "hero_a", "prompt": "hero sheet", "model": "nano-pro", "priority": "hero", "refs": [str(ref_a)]},
                {"job_id": "norm_b1", "prompt": "normal b1", "model": "nano2", "priority": "normal", "refs": [str(ref_b)]},
                {"job_id": "norm_a2", "prompt": "normal a2", "model": "nano2", "priority": "normal", "refs": [str(ref_a)]},
                {"job_id": "norm_explicit", "prompt": "normal exp", "model": "nano2", "priority": "normal", "count": 2, "refs": [str(ref_b)]},
                {
                    "job_id": "norm_ent",
                    "prompt": "@Hero1 in lab",
                    "model": "nano2",
                    "priority": "normal",
                    "refs": [str(ref_a)],
                    "reference_entities": ["ent-uuid-1"],
                    "reference_entity_names": ["Hero1"],
                },
            ]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli([
            "plan", "--work-dir", str(work_dir), "--jobs-file", str(jobs_json),
            "--count", "4", "--normal-count", "1", "--group-by-refs", "--batch-size", "7",
            *self._base_flags(),
        ])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        plan_data = json.loads((work_dir / "flow_image_plan.json").read_text(encoding="utf-8"))
        jobs = plan_data["jobs"]
        by_id = {j["job_id"]: j for j in jobs}
        self.assertEqual(by_id["hero_a"]["count"], 4)
        self.assertEqual(by_id["norm_b1"]["count"], 1)
        self.assertEqual(by_id["norm_a2"]["count"], 1)
        self.assertEqual(by_id["norm_explicit"]["count"], 2)
        self.assertEqual(by_id["norm_ent"]["count"], 1)
        self.assertEqual(by_id["norm_ent"]["reference_entities"], ["ent-uuid-1"])
        self.assertEqual(by_id["norm_ent"]["reference_entity_names"], ["Hero1"])

        # 按参考图稳定分组后，同 ref_a 的 hero_a 与 norm_a2 相邻，同 ref_b 的 norm_b1 与 norm_explicit 相邻
        order_ids = [j["job_id"] for j in jobs]
        self.assertEqual(order_ids, ["hero_a", "norm_a2", "norm_b1", "norm_explicit", "norm_ent"])

        # 合并校验 len(refs) + len(reference_entities) 上限（nano2-lite <= 3, nano2 <= 10）
        ok_lite, errs_lite, _ = adapters.validate_and_wave_jobs([
            {
                "job_id": "lite_over",
                "prompt": "@A @B test",
                "model": "nano2-lite",
                "refs": [str(ref_a), str(ref_b)],
                "reference_entities": ["e1", "e2"],
                "reference_entity_names": ["A", "B"],
            }
        ])
        self.assertFalse(ok_lite)
        self.assertIn("超过 nano2-lite 上限 3", "\n".join(errs_lite))

        ok_n2, errs_n2, _ = adapters.validate_and_wave_jobs([
            {
                "job_id": "n2_over",
                "prompt": "@A @B @C test",
                "model": "nano2",
                "refs": [str(ref_a)] * 8,
                "reference_entities": ["e1", "e2", "e3"],
                "reference_entity_names": ["A", "B", "C"],
            }
        ])
        self.assertFalse(ok_n2)
        self.assertIn("超过 nano2 上限 10", "\n".join(errs_n2))

    def test_v2_session_worker_hot_tab_rotation_and_403_disposal(self) -> None:
        import asyncio
        import flow_session_worker as session_worker

        # 1) _WarmPageLifecycle 常规上限与 WAF 恢复期收紧 + 超时换新
        lc = session_worker._WarmPageLifecycle(max_mints=10, max_age_sec=3600.0, recovery_max_mints=6, recovery_max_age_sec=2700.0)
        eff_m, eff_a = lc.effective_limits(recent_waf_recovery=False)
        self.assertGreaterEqual(eff_m, 8)
        self.assertLessEqual(eff_m, 10)
        self.assertGreaterEqual(eff_a, 3600.0 * 0.83)
        self.assertLessEqual(eff_a, 3600.0)

        rec_m, rec_a = lc.effective_limits(recent_waf_recovery=True)
        self.assertLessEqual(rec_m, 6)
        self.assertLessEqual(rec_a, 2700.0)

        lc_age = session_worker._WarmPageLifecycle(max_mints=10, max_age_sec=1.0)
        lc_age.page_created_ts -= 2.0
        self.assertIn("max_age_reached", lc_age.rotation_reason() or "")

        # 2) async _rotate_warm_page 改绑引用并关闭旧页签
        class FakePage:
            def __init__(self, name: str) -> None:
                self.name = name
                self.closed = False

            def is_closed(self) -> bool:
                return self.closed

            async def close(self) -> None:
                self.closed = True

        class FakeContext:
            def __init__(self) -> None:
                self.counter = 0

            def is_closed(self) -> bool:
                return False

            async def new_page(self) -> FakePage:
                self.counter += 1
                return FakePage(f"new_{self.counter}")

        class FakeTransport:
            def __init__(self, p: FakePage) -> None:
                self._page = p
                self._deferred_park_pending = True

        async def _check_async_rotate() -> None:
            q: asyncio.Queue[FakePage] = asyncio.Queue()
            old_p = FakePage("old")
            q.put_nowait(old_p)
            client = type("FakeClient", (), {})()
            client._context = FakeContext()
            client._pages = [old_p]
            client._page = old_p
            client._page_queue = q
            client.transport = FakeTransport(old_p)
            res = await session_worker._rotate_warm_page(client, "test_rotate")
            self.assertTrue(res["rotated"])
            self.assertTrue(old_p.closed)
            self.assertEqual(client._page.name, "new_1")
            self.assertEqual(client.transport._page.name, "new_1")
            self.assertFalse(client.transport._deferred_park_pending)

        asyncio.run(_check_async_rotate())

        # 3) --mock-ipc 端到端验证 rotate_page IPC、page_max_mints=2 自动换新与 403 立即销毁
        worker_script = SCRIPTS_DIR / "flow_session_worker.py"
        with runner.WarmSessionClient(
            sys.executable,
            worker_script,
            out_dir=self.root / "ipc_out",
            mock_ipc=True,
            page_max_mints=2,
            page_max_age_sec=3600.0,
        ) as client:
            client.proc.stdin.write(json.dumps({"op": "rotate_page", "reason": "manual_check"}) + "\n")
            client.proc.stdin.flush()
            r_rot = client._read_json_line(10.0)
            self.assertTrue(r_rot["ok"])
            self.assertEqual(r_rot["event"], "page_rotated")
            self.assertTrue(r_rot["rotated"])
            self.assertEqual(r_rot["page_mints"], 0)
            self.assertEqual(r_rot["page_rotations"], 1)

            r1 = client.generate({"job_id": "j1", "prompt": "cat", "model": "nano2", "count": 1})
            self.assertTrue(r1["ok"])
            r2 = client.generate({"job_id": "j2", "prompt": "dog", "model": "nano2", "count": 1})
            self.assertTrue(r2["ok"])
            # 第 3 次必定触发 >=1 次 max_mints_reached 预轮换（max_mints=2 -> target_mints in [1, 2]）
            r3 = client.generate({"job_id": "j3", "prompt": "bird", "model": "nano2", "count": 1})
            self.assertTrue(r3["ok"])
            self.assertGreaterEqual(r3["page_rotations"], 2)

            # 先手动归零当前页计数，再验证 403 WafRejectionError 必定立即销毁旧页签并精准 +1
            client.proc.stdin.write(json.dumps({"op": "rotate_page", "reason": "reset_before_waf"}) + "\n")
            client.proc.stdin.flush()
            r_pre = client._read_json_line(10.0)
            self.assertTrue(r_pre["ok"])
            prev_rot = r_pre["page_rotations"]

            r_waf = client.generate({"job_id": "j_waf", "prompt": "fox", "model": "nano2", "count": 1, "mock_behavior": "waf"})
            self.assertFalse(r_waf["ok"])
            self.assertTrue(r_waf["page_disposed_on_403"])
            self.assertEqual(r_waf["page_mints"], 0)
            self.assertEqual(r_waf["page_rotations"], prev_rot)
            self.assertTrue(r_waf["session_dead"])
            self.assertEqual(client.proc.wait(timeout=10), 0)

    def test_v2_same_image_counts_pool_while_content_policy_does_not(self) -> None:
        gov = guard.TrafficGovernor(self.ledger)
        pol = guard.TrafficPolicy()
        gov.record_event("image_i2i", "ep01", "si_job", 0.0, "SAME_IMAGE_SUSPECT", exit_code=0, model="nano2", quota_pool="nano2_shared", recaptcha_tokens=1, quota_units=4)
        gov.record_event("image_i2i", "ep01", "cp_job", 0.0, "CONTENT_POLICY", exit_code=5, model="nano2", quota_pool="nano2_shared", recaptcha_tokens=1, quota_units=4)
        s = gov.summarize_image(pol)
        self.assertEqual(s["pools"]["nano2_shared"]["used"], 4)

    def test_v2_heat_rest_due_cross_wave_with_explicit_threshold(self) -> None:
        from unittest import mock

        work_dir = self.root / "work_heat_cross"
        jobs_json = self.root / "jobs_heat_cross.json"
        jobs_json.write_text(json.dumps({
            "jobs": [
                {"job_id": "h1", "prompt": "wave1 shot 1", "model": "nano2"},
                {"job_id": "h2", "prompt": "wave1 shot 2", "model": "nano2"},
                {"job_id": "h3", "prompt": "wave2 shot 1", "model": "nano2"},
                {"job_id": "h4", "prompt": "wave2 shot 2", "model": "nano2"},
                {"job_id": "h5", "prompt": "wave3 shot 1", "model": "nano2"},
            ]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli([
            "plan", "--work-dir", str(work_dir), "--jobs-file", str(jobs_json),
            "--batch-size", "2", *self._base_flags(),
        ])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)

        sleep_calls: list[float] = []
        with mock.patch("flow_image_runner.time.sleep", side_effect=lambda s: sleep_calls.append(float(s))):
            rc_run, out_run, err_run = _run_cli([
                "run",
                "--work-dir", str(work_dir),
                "--lock-path", str(self.lock),
                "--max-waves", "3",
                "--daily-heat-rest-every", "4",
                "--wave-rest-min", "1", "--wave-rest-max", "1",
                "--min-gap-sec", "0", "--s2s-gap-sec", "0",
                *self._base_flags(),
            ])
        self.assertEqual(rc_run, guard.EXIT_OK, msg=err_run)
        self.assertEqual(json.loads(out_run)["completed"], 5)
        # 第 4 条完成后、第 5 条提交前跨波触发 1200-1800s 日内热度大休，且调用 record_heat_rest 清零
        self.assertTrue(any(1200.0 <= s <= 1800.0 for s in sleep_calls), msg=f"sleep_calls={sleep_calls}")
        s_after = guard.TrafficGovernor(self.ledger).summarize_image(guard.TrafficPolicy(image_daily_heat_rest_every=4))
        self.assertEqual(s_after["daily_image_submits"], 5)
        self.assertEqual(s_after["submits_since_heat_rest"], 1)
        self.assertFalse(s_after["heat_rest_due"])

    def test_v2_upscale_batch_sizes_and_ledger_fields(self) -> None:
        work_dir = self.root / "work_up_batch"
        jobs_json = self.root / "jobs_up_batch.json"
        jobs_json.write_text(json.dumps({
            "jobs": [
                {"job_id": f"u{i}", "prompt": f"upscale shot {i}", "model": "nano2"}
                for i in range(1, 7)
            ]
        }, ensure_ascii=False), encoding="utf-8")

        rc, _, err = _run_cli(["plan", "--work-dir", str(work_dir), "--jobs-file", str(jobs_json), "--count", "1", *self._base_flags()])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)
        rc, _, err = _run_cli(["run", *self._run_flags(work_dir)])
        self.assertEqual(rc, guard.EXIT_OK, msg=err)

        # 2K 默认单波 5 张，4K 默认单波 3 张
        rc_2k, out_2k, err_2k = _run_cli(["upscale", "--scale", "2k", "--dry-run", *self._run_flags(work_dir)])
        self.assertEqual(rc_2k, guard.EXIT_OK, msg=err_2k)
        d2k = json.loads(out_2k)
        self.assertEqual(d2k["batch_size"], 5)
        self.assertEqual(d2k["selected_count"], 5)
        self.assertEqual(len(d2k["remaining_targets"]), 1)

        rc_4k_dry, out_4k_dry, err_4k_dry = _run_cli(["upscale", "--scale", "4k", "--dry-run", *self._run_flags(work_dir)])
        self.assertEqual(rc_4k_dry, guard.EXIT_OK, msg=err_4k_dry)
        d4k = json.loads(out_4k_dry)
        self.assertEqual(d4k["batch_size"], 3)
        self.assertEqual(d4k["selected_count"], 3)
        self.assertEqual(len(d4k["remaining_targets"]), 3)

        # 实际执行 4K upscale 后，账本成功事件补齐 submit_start_ts 与 recaptcha_tokens=1（6 生图 + 3 放大 = 9 <= 硬顶 10）
        rc_4k, out_4k, err_4k = _run_cli(["upscale", "--scale", "4k", "--max-recaptcha-10m", "10", *self._run_flags(work_dir)])
        self.assertEqual(rc_4k, guard.EXIT_OK, msg=err_4k)
        self.assertEqual(json.loads(out_4k)["upscaled"], 3)
        events = json.loads(self.ledger.read_text(encoding="utf-8"))["events"]
        up_events = [e for e in events if e.get("action") == "image_upscale" and e.get("outcome") == "OK"]
        self.assertEqual(len(up_events), 3)
        for ev in up_events:
            self.assertEqual(ev.get("recaptcha_tokens"), 1)
            self.assertGreater(float(ev.get("submit_start_ts") or 0.0), 0.0)

    def test_v2_pre_submit_no_fixed_34_9s_lock_and_i2i_upload_jitter(self) -> None:
        from unittest import mock

        gov = guard.TrafficGovernor(self.ledger)
        policy = guard.TrafficPolicy()
        t0 = 1_760_000_000.0

        # 1) 常规 t2i（耗时 50s）：check_image_pre_submit 应返回 V2 底线 (<=15s) 而非旧版死板 34.9s，且暴露 last_ts
        with mock.patch.object(guard, "now_ts", return_value=t0 + 50.0):
            gov.record_event(
                "image_t2i", "ep02", "scene01", 0.0, "OK",
                model="nano-pro", quota_pool="nano_pro", recaptcha_tokens=1,
                submit_start_ts=t0, chrome_launch=False,
            )
        ok, wait_t2i, _, rc, summary = gov.check_image_pre_submit(
            "image_t2i", "nano-pro", policy, current_ts=t0 + 50.1, has_uploads=False,
        )
        self.assertTrue(ok)
        self.assertEqual(rc, guard.EXIT_OK)
        self.assertEqual(summary["last_ts"], t0 + 50.0)
        self.assertLessEqual(wait_t2i, 15.0)
        samples_t2i = [
            runner._calc_gap_sleep(summary, wait_t2i, is_first_in_run=False, now_ts=t0 + 50.1, has_uploads=False)
            for _ in range(32)
        ]
        self.assertTrue(all(14.8 <= x <= 30.0 for x in samples_t2i), msg=f"samples_t2i={samples_t2i}")
        self.assertGreater(len({round(x, 2) for x in samples_t2i}), 5)

        # 2) i2i 含参考图上传（耗时 60s）：额外 +15~25s 随机抖动，绝不锁死 34.9s
        with mock.patch.object(guard, "now_ts", return_value=t0 + 60.0):
            gov.record_event(
                "image_i2i", "ep02", "role01", 0.0, "OK",
                model="nano-pro", quota_pool="nano_pro", recaptcha_tokens=1,
                submit_start_ts=t0, upload_tokens=1, chrome_launch=False,
            )
        ok_i, wait_i2i, _, rc_i, summary_i = gov.check_image_pre_submit(
            "image_i2i", "nano-pro", policy, current_ts=t0 + 60.1, has_uploads=True,
        )
        self.assertTrue(ok_i)
        self.assertEqual(rc_i, guard.EXIT_OK)
        self.assertGreaterEqual(wait_i2i, 29.8)
        self.assertLessEqual(wait_i2i, 30.1)
        samples_i2i = [
            runner._calc_gap_sleep(summary_i, wait_i2i, is_first_in_run=False, now_ts=t0 + 60.1, has_uploads=True)
            for _ in range(32)
        ]
        self.assertTrue(all(29.8 <= x <= 47.0 for x in samples_i2i), msg=f"samples_i2i={samples_i2i}")
        self.assertGreater(len({round(x, 2) for x in samples_i2i}), 5)

        # 3) WAF 60m 恢复期（两阶探针结束后）：不再被旧版 60s F2S 锁死为 59.9s，恢复 80-110s S2S + 20-30s F2S 随机抖动
        gov_rec = guard.TrafficGovernor(self.root / "ledger_rec.json")
        with mock.patch.object(guard, "now_ts", return_value=t0 - 3000.0):
            gov_rec.trip_breaker("WAF 403", requires_manual_reset=True, is_waf=True, policy=policy)
        with mock.patch.object(guard, "now_ts", return_value=t0 - 200.0):
            gov_rec.reset_breaker(force=True)
        for idx_p, ts_p in enumerate((t0 - 150.0, t0 + 50.0), start=1):
            with mock.patch.object(guard, "now_ts", return_value=ts_p):
                gov_rec.record_event(
                    "image_t2i", "ep02", f"probe_{idx_p}", 0.0, "OK",
                    model="nano-pro", quota_pool="nano_pro", recaptcha_tokens=1,
                    submit_start_ts=ts_p - 50.0, chrome_launch=False,
                )
        ok_r, wait_r, _, rc_r, summary_r = gov_rec.check_image_pre_submit(
            "image_t2i", "nano-pro", policy, current_ts=t0 + 50.1, has_uploads=False,
        )
        self.assertTrue(ok_r)
        self.assertEqual(rc_r, guard.EXIT_OK)
        self.assertTrue(summary_r["recent_waf_recovery"])
        self.assertFalse(summary_r["in_waf_probe_phase"])
        self.assertLessEqual(wait_r, 30.1)
        samples_rec = [
            runner._calc_gap_sleep(summary_r, wait_r, is_first_in_run=False, now_ts=t0 + 50.1, has_uploads=False)
            for _ in range(32)
        ]
        self.assertTrue(all(29.8 <= x <= 60.0 for x in samples_rec), msg=f"samples_rec={samples_rec}")
        self.assertGreater(len({round(x, 2) for x in samples_rec}), 5)


class TestFlowPacingV21Fixes(unittest.TestCase):
    """V2.1 实测对齐 5 项精准修复全套离线回归测试（零真 Chrome、零联网、零写生产账本）。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ledger = self.root / "ledger_v21.json"
        self.lock = self.root / "lock_v21.lock"
        self.enterContext(patch.dict(os.environ, {"GFLOW_CLI_PROFILE": "default", "FLOW_ACCOUNTS_CONFIG": "off"}))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _create_mock_gflow_db(
        self,
        db_path: Path,
        rows: list[tuple[Any, ...]],
    ) -> None:
        """创建贴合真实 gflow-cli 0001_initial.sql + 0011 迁移的 UUID 主键 + created_at 测试库。"""
        import sqlite3
        import uuid

        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                """
                CREATE TABLE assets (
                    id TEXT PRIMARY KEY,
                    profile_name TEXT NOT NULL,
                    flow_project_id TEXT,
                    flow_media_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    metadata_json TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE local_files (
                    id TEXT PRIMARY KEY,
                    profile_name TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    sha256 TEXT,
                    created_at TEXT NOT NULL,
                    superseded_at TEXT
                )
                """
            )
            for idx, row in enumerate(rows):
                if len(row) == 8:
                    prof, pid, mid, kind, status, meta_json, path_str, sup_at = row
                    asset_id = str(uuid.uuid4())
                    created_at = f"2026-12-06T10:00:{idx:02d}.000Z"
                    sha_override = None
                else:
                    prof, pid, mid, kind, status, meta_json, path_str, sup_at, asset_id, created_at, sha_override = row
                conn.execute(
                    "INSERT INTO assets (id, profile_name, flow_project_id, flow_media_id, kind, status, created_at, metadata_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (asset_id, prof, pid, mid, kind, status, created_at, meta_json),
                )
                file_sha = sha_override if sha_override is not None else (adapters.sha256_file(Path(path_str)) if Path(path_str).is_file() else "")
                conn.execute(
                    "INSERT INTO local_files (id, profile_name, asset_id, path, sha256, created_at, superseded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (str(uuid.uuid4()), prof, asset_id, path_str, file_sha, created_at, sup_at),
                )
            conn.commit()
        finally:
            conn.close()

    def test_v21_1a_character_local_ref_dedupe_and_keep_override(self) -> None:
        import contextlib
        import io

        char_dir = self.root / "分集" / "第02集" / "人物"
        kf_dir = self.root / "分集" / "第02集" / "首尾及关键帧"
        scene_dir = self.root / "分集" / "第02集" / "场景"
        copy_dir = self.root / "copied_refs"

        portrait = _make_pattern_png(char_dir / "角色04_俞鸿钧_肖像.png", "a")
        copied_portrait = copy_dir / "random_alias_file.png"
        copied_portrait.parent.mkdir(parents=True, exist_ok=True)
        copied_portrait.write_bytes(portrait.read_bytes())
        keyframe = _make_pattern_png(kf_dir / "segment_01_俞鸿钧_首帧.png", "b")
        scene_ref = _make_pattern_png(scene_dir / "场景05_俞鸿钧办公室.png", "c")
        outfit_ref = _make_pattern_png(char_dir / "俞鸿钧_新服装_outfit.png", "d")

        registry = {
            "project_characters": {
                "proj-ep02": {
                    "角色04_俞鸿钧": {
                        "entity_id": "ent-yu-04",
                        "neutral_name": "RoleYuHongjun",
                        "role_name": "俞鸿钧",
                        "portrait_path": str(portrait),
                        "portrait_sha256": adapters.sha256_file(portrait),
                    }
                }
            }
        }
        jobs = [
            {
                "job_id": "only_char_ref",
                "prompt": "@RoleYuHongjun speaking in a dimly lit hall",
                "model": "nano-pro",
                "refs": [str(portrait), str(copied_portrait)],
                "reference_entities": ["ent-yu-04"],
                "reference_entity_names": ["RoleYuHongjun"],
                "subcmd": "i2i",
                "meta": {},
            },
            {
                "job_id": "mention_with_non_portrait_refs",
                "prompt": "Medium shot of @RoleYuHongjun reviewing documents",
                "model": "nano-pro",
                "refs": [str(portrait), str(keyframe), str(scene_ref), str(outfit_ref)],
                "reference_entities": [],
                "reference_entity_names": [],
                "subcmd": "i2i",
                "meta": {},
            },
            {
                "job_id": "name_rule_without_registry",
                "prompt": "@俞鸿钧 stands near the desk",
                "model": "nano-pro",
                "refs": [str(portrait), str(scene_ref)],
                "reference_entities": ["ent-yu-04"],
                "reference_entity_names": ["俞鸿钧"],
                "subcmd": "i2i",
                "meta": {},
            },
        ]

        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            deduped = adapters.dedupe_character_local_refs(
                jobs, character_registry=registry, target_project_id="proj-ep02", keep_character_local_refs=False,
            )
        self.assertIn("Flow角色防重传", err_buf.getvalue())

        # 1) 冗余路径 + 拷贝改名 SHA-256 肖像全部剔除 -> 降为 0 上传 t2i 路由，保留 reference_entities
        j0 = deduped[0]
        self.assertEqual(j0["refs"], [])
        self.assertEqual(j0["subcmd"], "t2i")
        self.assertEqual(j0["reference_entities"], ["ent-yu-04"])
        self.assertEqual(len(j0["meta"]["deduped_character_refs"]), 2)
        self.assertEqual(adapters.count_local_upload_refs(j0["refs"]), 0)

        # 2) prompt @Name 命中档案表：剔除肖像，绝不误删首帧/场景/新服装参考图
        j1 = deduped[1]
        self.assertEqual(j1["refs"], [str(keyframe), str(scene_ref), str(outfit_ref)])
        self.assertEqual(j1["subcmd"], "i2i")
        self.assertEqual(len(j1["meta"]["deduped_character_refs"]), 1)

        # 3) 无 registry 仅靠角色名+人物目录/肖像规则：剔除肖像，保留场景图
        deduped_no_reg = adapters.dedupe_character_local_refs(
            [jobs[2]], character_registry=None, keep_character_local_refs=False, emit_log=False,
        )
        self.assertEqual(deduped_no_reg[0]["refs"], [str(scene_ref)])
        self.assertEqual(deduped_no_reg[0]["meta"]["deduped_character_refs"][0]["reason"], "character_portrait_name_match")

        # 4) --keep-character-local-refs 显式覆盖保留原本地图
        kept = adapters.dedupe_character_local_refs(
            jobs, character_registry=registry, target_project_id="proj-ep02", keep_character_local_refs=True,
        )
        self.assertEqual(kept[0]["refs"], [str(portrait), str(copied_portrait)])

        # 5) _build_gflow_image_args 对剔除后仅剩 reference_entities 的任务走 image t2i 并透传 --reference-entity
        j0_full = {**j0, "aspect": "16:9", "count": 4, "out_file": str(self.root / "out_char.png")}
        cli_args = runner._build_gflow_image_args(j0_full, "nano-pro", project_id="proj-ep02")
        self.assertEqual(cli_args[:2], ["image", "t2i"])
        self.assertNotIn("--ref", cli_args)
        self.assertIn("--reference-entity", cli_args)
        self.assertIn("ent-yu-04", cli_args)

    def test_v21_1b_gflow_db_and_media_map_sha256_uuid_reuse_and_project_isolation(self) -> None:
        proj_id = "00000000-0000-4000-8000-000000000004"
        other_proj = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        uid_good = "11111111-2222-3333-4444-555555555555"
        uid_nocap = "22222222-2222-3333-4444-555555555555"
        uid_sup = "33333333-2222-3333-4444-555555555555"
        uid_other = "44444444-2222-3333-4444-555555555555"

        wave1_orig = _make_pattern_png(self.root / "wave1" / "role02_raw_1.png", "a")
        wave2_copy = self.root / "分集" / "第02集" / "人物" / "角色02_选优拷贝.png"
        wave2_copy.parent.mkdir(parents=True, exist_ok=True)
        wave2_copy.write_bytes(wave1_orig.read_bytes())

        nocap_file = _make_pattern_png(self.root / "wave1" / "nocap.png", "b")
        sup_file = _make_pattern_png(self.root / "wave1" / "superseded.png", "c")
        other_file = _make_pattern_png(self.root / "wave1" / "other_proj.png", "d")

        db_path = self.root / "mock_gflow.db"
        self._create_mock_gflow_db(db_path, [
            ("default", proj_id, uid_good, "image", "ready", json.dumps({"display_name": "Portrait of Role02"}), str(wave1_orig), None),
            ("default", proj_id, uid_nocap, "image", "ready", json.dumps({"display_name": ""}), str(nocap_file), None),
            ("default", proj_id, uid_sup, "image", "ready", json.dumps({"display_name": "Old Superseded"}), str(sup_file), "2026-12-06T10:00:00Z"),
            ("default", other_proj, uid_other, "image", "ready", json.dumps({"display_name": "Other Project Asset"}), str(other_file), None),
        ])

        jobs = [
            {"job_id": "j_copy", "prompt": "scene with role02", "model": "nano-pro", "refs": [str(wave2_copy)], "meta": {}},
            {"job_id": "j_nocap", "prompt": "scene nocap", "model": "nano-pro", "refs": [str(nocap_file)], "meta": {}},
            {"job_id": "j_sup", "prompt": "scene sup", "model": "nano-pro", "refs": [str(sup_file)], "meta": {}},
            {"job_id": "j_other", "prompt": "scene other", "model": "nano-pro", "refs": [str(other_file)], "meta": {}},
        ]
        reused = adapters.apply_project_media_reuse(
            jobs, proj_id, db_path=db_path, profile="default", use_gflow_db=True, emit_log=False,
        )

        # 拷贝改路径后按 SHA-256 命中同项目带非空 display_name 资产 -> 替换 UUID 且 0 本地上传
        self.assertEqual(reused[0]["refs"], [uid_good])
        self.assertEqual(reused[0]["meta"]["reused_media_original_refs"], [str(wave2_copy)])
        self.assertEqual(reused[0]["meta"]["reused_media_project_id"], proj_id)
        self.assertEqual(adapters.count_local_upload_refs(reused[0]["refs"]), 0)
        # 跨项目切回时自动还原本地路径
        self.assertEqual(runner._job_for_project(reused[0], other_proj)["refs"], [str(wave2_copy)])

        # 缺 display_name / superseded_at 非空 / 不同项目均严禁误复用
        self.assertEqual(reused[1]["refs"], [str(nocap_file)])
        self.assertEqual(reused[2]["refs"], [str(sup_file)])
        self.assertEqual(reused[3]["refs"], [str(other_file)])

        # --reuse-project-media-map（含 state.json 的 sha256 或仅 path map）同样支持跨路径 SHA-256 命中
        state_map = {
            "flow_project_id": proj_id,
            "jobs": {
                "w1_role": {
                    "status": "DONE",
                    "project_id": proj_id,
                    "out_file": str(self.root / "deleted_old_path.png"),
                    "media_id": uid_good,
                    "sha256": adapters.sha256_file(wave1_orig),
                }
            },
        }
        reused_map = adapters.apply_project_media_id_map([jobs[0]], state_map, proj_id)
        self.assertEqual(reused_map[0]["refs"], [uid_good])
        self.assertEqual(reused_map[0]["meta"]["reused_media_match_by"][str(wave2_copy)], "sha256")

    def test_v21_2_and_3_dual_token_window_and_uuid_zero_upload_exemption(self) -> None:
        from unittest import mock

        gov = guard.TrafficGovernor(self.ledger)
        policy = guard.TrafficPolicy(cross_modal_cooldown_sec=0.0, max_recaptcha_per_window=8, max_per_hour=24)
        t0 = 1_760_100_000.0

        # 3 次真实本地上传 i2i（每次 submit=1 + upload=1 => 共 6 token）+ 1 次本地未发包失败（不应计入）
        for i in range(3):
            with mock.patch.object(guard, "now_ts", return_value=t0 + i * 70.0):
                gov.record_event(
                    "image_i2i", "ep02", f"i2i_{i}", 0.0, "OK",
                    model="nano-pro", quota_pool="nano_pro",
                    recaptcha_tokens=1, upload_tokens=1, submit_start_ts=t0 + i * 70.0 - 40.0,
                    request_sent=True, chrome_launch=False,
                )
        with mock.patch.object(guard, "now_ts", return_value=t0 + 220.0):
            gov.record_event(
                "image_i2i", "ep02", "local_fail", 0.0, "LOCAL_PRE_SUBMIT",
                exit_code=23, model="nano-pro", quota_pool="nano_pro",
                recaptcha_tokens=0, upload_tokens=2, request_sent=False, chrome_launch=False,
            )

        s = gov.summarize_image(policy, current_ts=t0 + 230.0)
        self.assertEqual(s["waf_window_submit_tokens"], 3)
        self.assertEqual(s["waf_window_upload_tokens"], 3)
        # 10m 生成令牌窗仅计 submit_tokens（上传张数独立观测，不占用生成窗）
        self.assertEqual(s["waf_window_tokens"], 3)

        # 再记 4 次纯 t2i（submit_used=7/8）
        for k in range(4):
            with mock.patch.object(guard, "now_ts", return_value=t0 + 240.0 + k * 5.0):
                gov.record_event(
                    "image_t2i", "ep02", f"t2i_{k}", 0.0, "OK",
                    model="nano-pro", quota_pool="nano_pro",
                    recaptcha_tokens=1, upload_tokens=0, submit_start_ts=t0 + 210.0 + k * 5.0,
                    request_sent=True, chrome_launch=False,
                )

        # 当前 7/8：
        # (a) 含多张本地上传的 i2i（est_uploads=1 或 10）仅占 1 生成提交，7 < 8 必须放行，不因上传张数误拦
        ok_up, wait_up, _, rc_up, sum_up = gov.check_image_pre_submit(
            "image_i2i", "nano-pro", policy, current_ts=t0 + 280.0, has_uploads=True, est_uploads=10,
        )
        self.assertTrue(ok_up)
        self.assertEqual(rc_up, guard.EXIT_OK)
        self.assertEqual(sum_up["waf_request_tokens"], 1)
        self.assertFalse(sum_up["oversized_waf_request"])
        self.assertGreaterEqual(wait_up, 15.0)  # 真上传仍保留 +15s 保护独立上传桶

        # (b) 站内 UUID 复用的 i2i（has_uploads=False, est_uploads=0）放行且不加 +15s 上传额外等待
        ok_uuid, wait_uuid, _, rc_uuid, sum_uuid = gov.check_image_pre_submit(
            "image_i2i", "nano-pro", policy, current_ts=t0 + 280.0, has_uploads=False, est_uploads=0,
        )
        self.assertTrue(ok_uuid)
        self.assertEqual(rc_uuid, guard.EXIT_OK)
        self.assertLessEqual(wait_uuid, 10.1)

        # (c) 资产上传桶熔断期间：真上传被拦，站内 UUID 复用（est_uploads=0）照常放行
        with mock.patch.object(guard, "now_ts", return_value=t0 + 281.0):
            gov.trip_upload_breaker("POST /assets 429", cooldown_sec=3600.0)
        ok_up_blk, _, _, rc_blk, _ = gov.check_image_pre_submit(
            "image_i2i", "nano-pro", policy, current_ts=t0 + 282.0, has_uploads=True, est_uploads=1,
        )
        self.assertFalse(ok_up_blk)
        self.assertEqual(rc_blk, guard.EXIT_TRAFFIC_CAP)
        ok_uuid_pass, _, _, rc_pass, _ = gov.check_image_pre_submit(
            "image_i2i", "nano-pro", policy, current_ts=t0 + 282.0, has_uploads=False, est_uploads=0,
        )
        self.assertTrue(ok_uuid_pass)
        self.assertEqual(rc_pass, guard.EXIT_OK)

        # 确认 count_local_upload_refs 精准排除站内 UUID
        uid = "11111111-2222-3333-4444-555555555555"
        self.assertEqual(adapters.count_local_upload_refs([uid]), 0)
        self.assertEqual(adapters.count_local_upload_refs([uid, str(self.root / "local.png")]), 1)

    def test_v21_4_page_defaults_rotation_log_and_observability_persistence(self) -> None:
        import asyncio
        import contextlib
        import io
        import flow_session_worker as session_worker

        # 1) CLI / Worker 默认参数统一对齐 ui_automation 兜底与老化余量 (24 / 3300.0)
        parser = runner.build_parser()
        parsed_run = parser.parse_args(["run", "--work-dir", str(self.root)])
        self.assertEqual(parsed_run.page_max_mints, guard.DAEMON_PAGE_MAX_MINTS)
        self.assertEqual(parsed_run.page_max_age_sec, guard.DAEMON_PAGE_MAX_AGE)
        self.assertEqual(parsed_run.page_max_mints, 24)
        self.assertEqual(parsed_run.page_max_age_sec, 3300.0)
        sw_args = session_worker._build_parser().parse_args([])
        self.assertEqual(sw_args.page_max_mints, 24)
        self.assertEqual(sw_args.page_max_age_sec, 3300.0)

        # 2) rotate_warm_page 失败路径与成功路径均输出结构化 stderr 日志
        class _DummyLock:
            def __init__(self, busy: bool) -> None:
                self._busy = busy
            def locked(self) -> bool:
                return self._busy
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False

        class _DummyClient:
            def __init__(self, busy: bool) -> None:
                self._relaunch_lock = _DummyLock(busy)

        err_fail = io.StringIO()
        with contextlib.redirect_stderr(err_fail):
            res_fail = asyncio.run(guard.rotate_warm_page(_DummyClient(busy=True), reason="idle_check"))
        self.assertFalse(res_fail["rotated"])
        self.assertIn("[Flow页签轮换]", err_fail.getvalue())
        self.assertIn('"detail":"locks_busy"', err_fail.getvalue())

        # 3) warm mock-ipc 运行后 state.json、log.jsonl 与 status 均落盘页签可观测字段
        work_dir = self.root / "work_obs"
        jobs_json = self.root / "jobs_obs.json"
        jobs_json.write_text(json.dumps({"jobs": [
            {"job_id": "obs_1", "prompt": "tea cup", "model": "nano2", "count": 1},
            {"job_id": "obs_2", "prompt": "teapot", "model": "nano2", "count": 1},
        ]}, ensure_ascii=False), encoding="utf-8")
        base_flags = ["--ledger-path", str(self.ledger), "--gflow-db", "none"]
        rc, _, err = _run_cli(["plan", "--work-dir", str(work_dir), "--jobs-file", str(jobs_json), *base_flags])
        self.assertEqual(rc, 0, err)
        rc, _, err = _run_cli([
            "run", "--work-dir", str(work_dir), "--session-mode", "warm", "--worker-mock-ipc",
            "--gflow-python", sys.executable, "--lock-path", str(self.lock), "--no-sleep",
            "--page-max-mints", "1", *base_flags,
        ])
        self.assertEqual(rc, 0, err)

        state = json.loads((work_dir / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["session_mode"], "warm")
        self.assertEqual(state["page_rotations"], 1)
        self.assertEqual(state["page_mints"], 1)
        self.assertIn("page_age_sec", state)
        self.assertIn("page_idle_sec", state)
        self.assertEqual(state["jobs"]["obs_2"]["page_rotations"], 1)
        self.assertTrue(state["jobs"]["obs_2"]["page_rotated"])

        log_rows = [json.loads(ln) for ln in (work_dir / "flow_image_log.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        done_rows = [r for r in log_rows if r.get("event") == "DONE"]
        self.assertEqual(len(done_rows), 2)
        self.assertEqual(done_rows[-1]["page_rotations"], 1)
        self.assertEqual(done_rows[-1]["session_mode"], "warm")

        rc, out_st, err = _run_cli(["status", "--work-dir", str(work_dir), *base_flags])
        self.assertEqual(rc, 0, err)
        st_json = json.loads(out_st)
        self.assertEqual(st_json["page_rotations"], 1)
        self.assertEqual(st_json["page_mints"], 1)

    def test_v21_5_explicit_heat_rest_force_stops_worker_daemon(self) -> None:
        from unittest import mock

        work_dir = self.root / "work_heat_force"
        jobs_json = self.root / "jobs_heat_force.json"
        jobs_json.write_text(json.dumps({"jobs": [
            {"job_id": "h1", "prompt": "lantern", "model": "nano2", "count": 1},
            {"job_id": "h2", "prompt": "bridge", "model": "nano2", "count": 1},
        ]}, ensure_ascii=False), encoding="utf-8")
        base_flags = ["--ledger-path", str(self.ledger), "--gflow-db", "none"]
        rc, _, err = _run_cli(["plan", "--work-dir", str(work_dir), "--jobs-file", str(jobs_json), "--batch-size", "6", *base_flags])
        self.assertEqual(rc, 0, err)

        close_calls: list[bool] = []

        class _FakeDaemonClient:
            already_running = False
            chrome_launch_id = "fake-launch"
            calls_sent = 0
            def generate(self, payload, timeout=420):
                self.calls_sent += 1
                out_f = Path(payload["output_file"])
                out_f.parent.mkdir(parents=True, exist_ok=True)
                _make_pattern_png(out_f, "a")
                return {
                    "ok": True, "exit_code": 0, "profile": payload.get("profile") or "default", "project_id": "proj-heat",
                    "images": [str(out_f)], "media_ids": [f"mid-{payload['job_id']}"],
                    "upload_tokens": 0, "request_sent": True,
                    "page_mints": 1, "page_rotations": 0, "page_age_sec": 2.0, "page_idle_sec": 0.0,
                }
            def close(self, force_stop: bool = False) -> dict[str, Any]:
                close_calls.append(bool(force_stop))
                return {"ok": True, "stopped": True, "was_running": True}

        with mock.patch.object(runner, "_image_session_mode", return_value="daemon"), \
             mock.patch.object(runner, "_start_image_session", side_effect=lambda *a, **kw: _FakeDaemonClient()), \
             mock.patch.object(runner.time, "sleep", return_value=None):
            rc, _, err = _run_cli([
                "run", "--work-dir", str(work_dir), "--lock-path", str(self.lock),
                "--daily-heat-rest-every", "1", "--s2s-gap-sec", "0", "--finish-floor-sec", "0",
                "--min-gap-sec", "0", *base_flags,
            ])
        self.assertEqual(rc, 0, err)
        # h1 完成后累计 1 次达到 daily_heat_rest_every=1，在跑 h2 前触发 heat_rest_due 并必须传 force_stop=True 强关 daemon
        self.assertIn(True, close_calls)

    def test_v21_1a_plan_run_e2e_mentions_and_reversible_switches(self) -> None:
        # 覆盖 GPT P1-1(防双重标准化), P1-2(@Anna. / @@Anna / 中文紧邻 / scenes/Anna.png), P1-3(可逆开关/跨项目重绑/落盘), P1-4(SDK实体契约)
        char_dir = self.root / "characters"
        scene_dir = self.root / "scenes"
        misc_dir = self.root / "misc"
        anna_portrait = _make_pattern_png(char_dir / "Anna.png", "a")
        anna_scene = _make_pattern_png(scene_dir / "Anna.png", "b")
        anna_misc = _make_pattern_png(misc_dir / "Anna.png", "c")

        reg_file = self.root / "char_reg.json"
        reg_file.write_text(json.dumps({
            "project_characters": {
                "proj-a": {
                    "Anna": {
                        "entity_id": "ent-anna-a",
                        "neutral_name": "Anna",
                        "portrait_path": str(anna_portrait),
                        "portrait_sha256": adapters.sha256_file(anna_portrait),
                    }
                },
                "proj-b": {
                    "Anna": {
                        "entity_id": "ent-anna-b",
                        "neutral_name": "Anna",
                        "portrait_path": str(anna_portrait),
                        "portrait_sha256": adapters.sha256_file(anna_portrait),
                    }
                },
            }
        }, ensure_ascii=False), encoding="utf-8")

        jobs_file = self.root / "jobs_e2e_1a.json"
        jobs_file.write_text(json.dumps({
            "project_id": "proj-a",
            "jobs": [
                {
                    "job_id": "mention_dot",
                    "prompt": "Close up of @Anna. She smiles softly.",
                    "model": "nano-pro",
                    "count": 1,
                    "refs": [str(anna_portrait), str(anna_scene), str(anna_misc)],
                },
                {
                    "job_id": "escaped_and_cjk_adjacent",
                    "prompt": "看@Anna 以及字面 @@Anna 在雨中",
                    "model": "nano-pro",
                    "count": 1,
                    "refs": [str(anna_portrait)],
                },
                {
                    "job_id": "entity_no_name",
                    "prompt": "Standing in rain",
                    "model": "nano-pro",
                    "count": 1,
                    "refs": [str(anna_portrait)],
                    "reference_entities": ["ent-anna-a"],
                },
            ],
        }, ensure_ascii=False), encoding="utf-8")

        work_dir = self.root / "work_1a_e2e"
        base = ["--ledger-path", str(self.ledger), "--gflow-db", "none"]
        rc, _, err = _run_cli([
            "plan", "--work-dir", str(work_dir), "--jobs-file", str(jobs_file),
            "--character-registry", str(reg_file), *base,
        ])
        self.assertEqual(rc, 0, err)
        plan_data = json.loads((work_dir / "flow_image_plan.json").read_text(encoding="utf-8"))
        by_id = {j["job_id"]: j for j in plan_data["jobs"]}

        # 1) 真实 cmd_plan 链路（经 _collect_character_registry_sources -> dedupe_character_local_refs）不能丢字段：
        #    @Anna. 命中 Anna -> 剔除 characters/Anna.png，但绝不误删 scenes/Anna.png 与 misc/Anna.png
        self.assertEqual(by_id["mention_dot"]["refs"], [str(anna_scene), str(anna_misc)])
        self.assertEqual(len(by_id["mention_dot"]["meta"]["deduped_character_refs"]), 1)
        # 2) 中文紧邻 看@Anna 与 @@Anna 转义均不被 SDK 解析为 mention -> 保留本地肖像防失角
        self.assertEqual(by_id["escaped_and_cjk_adjacent"]["refs"], [str(anna_portrait)])
        # 3) 省略 reference_entity_names 允许通过 plan，且经 entity_id 命中注册表剔除肖像 -> t2i，CLI 不丢失 --reference-entity
        self.assertEqual(by_id["entity_no_name"]["refs"], [])
        self.assertEqual(by_id["entity_no_name"]["subcmd"], "t2i")
        cli_ent_only = runner._build_gflow_image_args(by_id["entity_no_name"], "nano-pro", project_id="proj-a")
        self.assertIn("--reference-entity", cli_ent_only)
        self.assertIn("ent-anna-a", cli_ent_only)
        self.assertNotIn("--reference-entity-name", cli_ent_only)

        # 4) run --keep-character-local-refs 必须真正恢复 plan 已剔除的本地肖像
        rc_keep, out_keep, err_keep = _run_cli([
            "run", "--work-dir", str(work_dir), "--dry-run", "--keep-character-local-refs",
            "--character-registry", str(reg_file), *base,
        ])
        self.assertEqual(rc_keep, 0, err_keep)
        keep_jobs = {j["job_id"]: j for j in json.loads(out_keep)["jobs"]}
        self.assertEqual(keep_jobs["mention_dot"]["est_uploads"], 3)
        self.assertEqual(keep_jobs["entity_no_name"]["est_uploads"], 1)
        self.assertEqual(keep_jobs["entity_no_name"]["subcmd"], "i2i")

        # 5a) 跨项目切换至已知项目 proj-b：省略名称的 ent-anna-a 通过源项目稳定键真实重绑定至 ent-anna-b 且 0 上传
        rc_b, out_b, err_b = _run_cli([
            "run", "--work-dir", str(work_dir), "--dry-run", "--project-id", "proj-b",
            "--character-registry", str(reg_file), *base,
        ])
        self.assertEqual(rc_b, 0, err_b)
        b_jobs = {j["job_id"]: j for j in json.loads(out_b)["jobs"]}
        self.assertIn("ent-anna-b", b_jobs["entity_no_name"]["gflow_args"])
        self.assertNotIn("ent-anna-a", b_jobs["entity_no_name"]["gflow_args"])
        self.assertEqual(b_jobs["entity_no_name"]["est_uploads"], 0)

        # 5b) 跨项目切换至未知项目 proj-c：
        #     - 纯 @Anna. 任务因目标项目无对应实体被明确拦截拒绝盲提交
        rc_sw_mention, _, err_sw_mention = _run_cli([
            "run", "--work-dir", str(work_dir), "--dry-run", "--project-id", "proj-c",
            "--jobs", "mention_dot", "--character-registry", str(reg_file), *base,
        ])
        self.assertEqual(rc_sw_mention, guard.EXIT_VALIDATION_ERROR)
        self.assertIn("无唯一对应实体", err_sw_mention)
        #     - 无 @Name 的实体任务剥离旧项目实体 ent-anna-a 并恢复本地肖像
        rc_sw, out_sw, err_sw = _run_cli([
            "run", "--work-dir", str(work_dir), "--dry-run", "--project-id", "proj-c",
            "--jobs", "entity_no_name", "--character-registry", str(reg_file), *base,
        ])
        self.assertEqual(rc_sw, 0, err_sw)
        sw_jobs = {j["job_id"]: j for j in json.loads(out_sw)["jobs"]}
        self.assertNotIn("ent-anna-a", sw_jobs["entity_no_name"]["gflow_args"])
        self.assertEqual(sw_jobs["entity_no_name"]["est_uploads"], 1)

        # 6) 实际 warm mock-ipc 运行，验证运行时转换持久化到 state.json 与 log.jsonl
        rc_run, _, err_run = _run_cli([
            "run", "--work-dir", str(work_dir), "--session-mode", "warm", "--worker-mock-ipc",
            "--gflow-python", sys.executable, "--lock-path", str(self.lock), "--no-sleep",
            "--character-registry", str(reg_file), "--jobs", "mention_dot", *base,
        ])
        self.assertEqual(rc_run, 0, err_run)
        st = json.loads((work_dir / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st["jobs"]["mention_dot"]["effective_refs"], [str(anna_scene), str(anna_misc)])
        self.assertEqual(len(st["jobs"]["mention_dot"]["deduped_character_refs"]), 1)

        # 7) 静态校验按 SDK 契约拒绝非法 entity_id 与超限 @mentions
        ok_inv, errs_inv, _ = adapters.validate_and_wave_jobs([
            {"job_id": "bad_eid", "prompt": "x", "model": "nano2", "reference_entities": ["bad'id_1"]},
            {"job_id": "over_mention", "prompt": "@A @B @C @D walk", "model": "nano2-lite", "refs": []},
        ])
        self.assertFalse(ok_inv)
        self.assertIn("非法 reference_entities ID", "\n".join(errs_inv))
        self.assertIn("@mentions=4", "\n".join(errs_inv))

    def test_v21_1b_real_schema_created_at_overwrite_uri_and_same_image(self) -> None:
        from unittest import mock
        # 覆盖 GPT P1-5(覆盖路径拒旧UUID/运行态仅DONE+同project_id), P1-6(UUID主键created_at排序/多profile/特殊URI), P1-7(坏图/UUID Same Image)
        proj = "00000000-0000-4000-8000-000000000004"
        uid_old = "ffffffff-2222-3333-4444-555555555555"  # 刻意让旧记录 UUID 字典序更大
        uid_new = "00000001-2222-3333-4444-555555555555"  # 刻意让新记录 UUID 字典序更小但 created_at 更新
        uid_other_prof = "99999999-2222-3333-4444-555555555555"

        img_a = _make_pattern_png(self.root / "img_a.png", "a")
        img_copy = self.root / "copy_a.png"
        img_copy.write_bytes(img_a.read_bytes())
        orig_sha_a = adapters.sha256_file(img_a)

        # 含 # / % / 中文 / 空格 的 DB 路径验证只读 URI 转义
        special_db = self.root / "db#1%20中文 空格" / "gflow#test%20.db"
        self._create_mock_gflow_db(special_db, [
            ("p1", proj, uid_old, "image", "ready", json.dumps({"display_name": "Old"}), str(img_a), None, "zzzz-asset-old", "2026-12-06T08:00:00.000Z", orig_sha_a),
            ("p1", proj, uid_new, "image", "ready", json.dumps({"display_name": "New"}), str(img_a), None, "aaaa-asset-new", "2026-12-06T09:00:00.000Z", orig_sha_a),
            ("p2", proj, uid_other_prof, "image", "ready", json.dumps({"display_name": "OtherProf"}), str(img_a), None, "mmmm-asset-p2", "2026-12-06T10:00:00.000Z", orig_sha_a),
        ])

        # 1) 按 created_at DESC 命中 uid_new 而非字典序更大的 uid_old，且按 profile 严格隔离
        db_map_p1 = adapters.load_gflow_db_project_media_map(proj, db_path=special_db, profile="p1")
        self.assertEqual(db_map_p1["sha256_map"][orig_sha_a.lower()], uid_new)
        self.assertEqual(db_map_p1["map"][str(img_a)], uid_new)
        # Windows UNC URI 构造验证
        with mock.patch.object(adapters.sys, "platform", "win32"):
            unc_uri = adapters._sqlite_readonly_uri(Path(r"\\filesrv\share#1\gflow%20.db"))
        self.assertEqual(unc_uri, "file:////filesrv/share%231/gflow%2520.db?mode=ro")

        # 2) 原路径被新内容覆盖后：严禁命中旧 UUID，也不能把新内容哈希误绑到旧 UUID
        _make_pattern_png(img_a, "d")
        overwritten_copy = self.root / "new_content_copy.png"
        overwritten_copy.write_bytes(img_a.read_bytes())
        res_ov = adapters.apply_project_media_id_map(
            [
                {"job_id": "j_overwritten", "refs": [str(img_a)], "meta": {}},
                {"job_id": "j_overwritten_copy", "refs": [str(overwritten_copy)], "meta": {}},
                {"job_id": "j_old_copy_still_valid", "refs": [str(img_copy)], "meta": {}},
            ],
            db_map_p1,
            proj,
        )
        self.assertEqual(res_ov[0]["refs"], [str(img_a)])
        self.assertEqual(res_ov[1]["refs"], [str(overwritten_copy)])
        self.assertEqual(res_ov[2]["refs"], [uid_new])

        # 3) _prepare_runtime_media_map 严禁认领缺 project_id 或非 DONE 状态的条目
        img_done = _make_pattern_png(self.root / "done_img.png", "b")
        img_fail = _make_pattern_png(self.root / "fail_img.png", "c")
        fake_state = {
            "jobs": {
                "ok_job": {"status": "DONE", "project_id": proj, "out_file": str(img_done), "media_id": uid_new, "sha256": adapters.sha256_file(img_done)},
                "no_pid_job": {"status": "DONE", "out_file": str(img_fail), "media_id": uid_old, "sha256": adapters.sha256_file(img_fail)},
                "failed_job": {"status": "FAILED", "project_id": proj, "out_file": str(img_fail), "media_id": uid_old, "sha256": adapters.sha256_file(img_fail)},
            }
        }
        rt_map = runner._prepare_runtime_media_map(fake_state, None, proj)
        rt_out = adapters.apply_project_media_id_map(
            [
                {"job_id": "use_done", "refs": [str(img_done)], "meta": {}},
                {"job_id": "use_fail", "refs": [str(img_fail)], "meta": {}},
            ],
            rt_map,
            proj,
        )
        self.assertEqual(rt_out[0]["refs"], [uid_new])
        self.assertEqual(rt_out[1]["refs"], [str(img_fail)])

        # 4) run --no-gflow-db-reuse 必须撤销 plan 阶段已由 gflow.db 物化的 UUID
        work_db = self.root / "work_no_db"
        jobs_db = self.root / "jobs_no_db.json"
        jobs_db.write_text(json.dumps({
            "project_id": proj,
            "jobs": [{"job_id": "db_job", "prompt": "cat", "model": "nano2", "count": 1, "refs": [str(img_copy)]}],
        }, ensure_ascii=False), encoding="utf-8")
        rc_p, _, err_p = _run_cli([
            "plan", "--work-dir", str(work_db), "--jobs-file", str(jobs_db),
            "--gflow-db", str(special_db), "--profile", "p1", "--ledger-path", str(self.ledger),
        ])
        self.assertEqual(rc_p, 0, err_p)
        plan_db = json.loads((work_db / "flow_image_plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan_db["jobs"][0]["refs"], [uid_new])
        rc_ndb, out_ndb, err_ndb = _run_cli([
            "run", "--work-dir", str(work_db), "--dry-run", "--no-gflow-db-reuse",
            "--ledger-path", str(self.ledger),
        ])
        self.assertEqual(rc_ndb, 0, err_ndb)
        self.assertEqual(json.loads(out_ndb)["jobs"][0]["est_uploads"], 1)

        # 5) Same Image 门禁：损坏候选图不抛错返回 corrupt=True；纯 UUID media_id / 登记 SHA 拦截 + unverifiable_refs 显式标出
        corrupt_png = self.root / "corrupt.png"
        corrupt_png.write_bytes(b"NOT_A_VALID_PNG_DATA" * 100)
        ok_cor, det_cor = adapters.check_same_image_bug(corrupt_png, [str(img_done)], min_bytes=32)
        self.assertFalse(ok_cor)
        self.assertTrue(det_cor.get("corrupt"))

        ok_mid, det_mid = adapters.check_same_image_bug(img_done, [uid_new], min_bytes=32, out_media_id=uid_new)
        self.assertFalse(ok_mid)
        self.assertEqual(det_mid["method"], "media_id")

        ok_sha, det_sha = adapters.check_same_image_bug(img_done, [uid_old], min_bytes=32, ref_sha256s={adapters.sha256_file(img_done)})
        self.assertFalse(ok_sha)
        self.assertEqual(det_sha["method"], "registered_sha256")

        ok_unv, det_unv = adapters.check_same_image_bug(img_done, [uid_old], min_bytes=32, out_media_id="aaaaaaaa-0000-0000-0000-000000000000")
        self.assertTrue(ok_unv)
        self.assertEqual(det_unv["unverifiable_ref_count"], 1)
        self.assertEqual(det_unv["method"], "uuid_meta_only")

    def test_v21_2_and_3_window_edges_failed_upload_and_video_uuid(self) -> None:
        from unittest import mock
        # 覆盖 GPT P1-8(严格边界/恢复期/空窗超大请求/submit_tokens优先级/结构化wait/character豁免) & P1-9(上传已发而生成未发/视频UUID)
        import flow_runner as video_runner
        import flow_video_worker as video_worker

        gov = guard.TrafficGovernor(self.ledger)
        policy = guard.TrafficPolicy(cross_modal_cooldown_sec=0.0, max_recaptcha_per_window=8, peak_max_recaptcha_per_window=6)
        t0 = 1_760_200_000.0

        # 1) submit_tokens 优先于 recaptcha_tokens + 精确到期边界 ev_ts == ts - 600.0 已滑出窗口
        with mock.patch.object(guard, "now_ts", return_value=t0):
            gov.record_event(
                "image_t2i", "ep", "j_sub_prio", 0.0, "OK",
                recaptcha_tokens=1, submit_tokens=2, upload_tokens=0, request_sent=True, chrome_launch=False,
            )
        s_in = gov.summarize_image(policy, current_ts=t0 + 599.0)
        self.assertEqual(s_in["waf_window_submit_tokens"], 2)
        s_exact = gov.summarize_image(policy, current_ts=t0 + 600.0)
        self.assertEqual(s_exact["waf_window_tokens"], 0)

        # 2) 上传已发 (uploads_sent=True, upload_tokens=2) 但生成未发 (request_sent=False)：独立观测保留 upload_tokens=2，但不占 10m 生成令牌窗
        with mock.patch.object(guard, "now_ts", return_value=t0 + 610.0):
            gov.record_event(
                "image_i2i", "ep", "j_up_only", 0.0, "UI_DRIFT",
                exit_code=1, recaptcha_tokens=0, upload_tokens=2,
                request_sent=False, uploads_sent=True, chrome_launch=False,
            )
        s_up = gov.summarize_image(policy, current_ts=t0 + 620.0)
        self.assertEqual(s_up["waf_window_submit_tokens"], 0)
        self.assertEqual(s_up["waf_window_upload_tokens"], 2)
        self.assertEqual(s_up["waf_window_tokens"], 0)

        # 3) 多图参考请求（如 8–10 张本地图生图或 7 张多图 r2v）仅占 1 生成提交，不再因上传张数触发 10m 窗阻断；仅当 submit_tokens 满窗（8/8）时拦截并返回结构化 wait > 0
        ok_big_pass, _, _, rc_big_pass, sum_big_pass = gov.check_image_pre_submit(
            "image_i2i", "nano-pro", policy, current_ts=t0 + 620.0, has_uploads=True, est_uploads=10,
        )
        self.assertTrue(ok_big_pass)
        self.assertEqual(rc_big_pass, guard.EXIT_OK)
        self.assertEqual(sum_big_pass["waf_request_tokens"], 1)

        ok_r2v_pass, _, _, rc_r2v_pass = gov.check_pre_submit(
            20.0, 0.0, policy, current_ts=t0 + 620.0, action="r2v", has_uploads=True, est_uploads=7,
        )
        self.assertTrue(ok_r2v_pass)
        self.assertEqual(rc_r2v_pass, guard.EXIT_OK)

        # 4) 满窗（8 次真实 submit）时：图像/视频均拦截且返回结构化 wait > 0；character 动作豁免 10m 窗预检
        for k in range(8):
            with mock.patch.object(guard, "now_ts", return_value=t0 + 2000.0 + k * 5.0):
                gov.record_event("image_t2i", "ep", f"fill_{k}", 0.0, "OK", recaptcha_tokens=1, request_sent=True, chrome_launch=False)
        ok_full_blk, wait_full_blk, _, rc_full_blk, sum_full_blk = gov.check_image_pre_submit(
            "image_i2i", "nano-pro", policy, current_ts=t0 + 2050.0, has_uploads=True, est_uploads=2,
        )
        self.assertFalse(ok_full_blk)
        self.assertEqual(rc_full_blk, guard.EXIT_TRAFFIC_CAP)
        self.assertGreater(wait_full_blk, 540.0)
        self.assertEqual(sum_full_blk["next_waf_slot_wait_sec_for_request"], wait_full_blk)
        ok_char, _, _, rc_char = gov.check_pre_submit(0.0, 0.0, policy, current_ts=t0 + 2050.0, action="character")
        self.assertTrue(ok_char)
        self.assertEqual(rc_char, guard.EXIT_OK)

        # 5) 视频侧统一排除站内 UUID：worker 与 runner 均仅计真实本地文件，且纯 UUID 视频免受上传桶拦截
        uid = "11111111-2222-3333-4444-555555555555"
        self.assertEqual(video_worker._compute_upload_tokens({"start_image": uid, "end_image": str(self.root / "e.png"), "reference_images": [uid]}), 1)
        self.assertEqual(video_runner._count_video_job_local_uploads({"gflow_args": ["video", "i2v", "-i", uid, "-e", str(self.root / "e.png")]}), 1)
        with mock.patch.object(guard, "now_ts", return_value=t0 + 2800.0):
            gov.trip_upload_breaker("upload 429", cooldown_sec=3600.0)
        ok_v_uuid, _, _, rc_v_uuid = gov.check_pre_submit(
            0.0, 0.0, policy, current_ts=t0 + 2810.0, action="i2v", has_uploads=False, est_uploads=0,
        )
        self.assertTrue(ok_v_uuid)
        self.assertEqual(rc_v_uuid, guard.EXIT_OK)
        ok_v_local, _, _, rc_v_local = gov.check_pre_submit(
            0.0, 0.0, policy, current_ts=t0 + 2810.0, action="i2v", has_uploads=True, est_uploads=1,
        )
        self.assertFalse(ok_v_local)
        self.assertEqual(rc_v_local, guard.EXIT_TRAFFIC_CAP)

    def test_v21_4_and_5_rotation_stderr_io_stale_telemetry_and_safe_daemon_stop(self) -> None:
        from unittest import mock
        import time
        # 覆盖 GPT P0-2(安全强停/防PID复用误杀/大休回执), P1-10(真实轮换/stderr OSError/缺失值清旧值/看板), P2-1(残余默认值对齐)
        import asyncio
        import inspect
        import flow_runner as video_runner
        import flow_session_worker as session_worker
        import flow_video_worker as video_worker

        # 1) 全链路默认常量统一为 9 / 3300.0
        for fn in (
            video_runner._launch_video_daemon,
            video_runner.start_video_daemon,
            video_runner.VideoWarmSessionClient.__init__,
            video_runner.VideoDaemonSessionClient.connect_or_start,
        ):
            sig = inspect.signature(fn)
            self.assertEqual(sig.parameters["page_max_mints"].default, guard.DAEMON_PAGE_MAX_MINTS)
            self.assertEqual(sig.parameters["page_max_age_sec"].default, guard.DAEMON_PAGE_MAX_AGE)
        self.assertIn("3300.0", video_worker._build_parser().format_help())

        # 2) rotate_warm_page 真实成功分支 + stderr 写入抛 OSError 时不破坏轮换结果
        class _FakePage:
            def __init__(self, tag: str) -> None:
                self.tag = tag
                self.closed = False
            async def close(self) -> None:
                self.closed = True

        class _FakeContext:
            async def new_page(self):
                return _FakePage("new")

        class _FakeQueue:
            def __init__(self, item) -> None:
                self.items = [item]
            def qsize(self) -> int:
                return len(self.items)
            def get_nowait(self):
                return self.items.pop(0)
            def put_nowait(self, item) -> None:
                self.items.append(item)

        class _FakeTransport:
            def __init__(self, page) -> None:
                self._page = page
                self._generate_lock = None
            def rebind_page(self, new_page) -> None:
                self._page = new_page

        old_p = _FakePage("old")
        fake_cli = type("_C", (), {
            "_context": _FakeContext(),
            "_page": old_p,
            "_pages": [old_p],
            "_page_queue": _FakeQueue(old_p),
            "transport": _FakeTransport(old_p),
            "_relaunch_gate": None,
            "_relaunch_lock": None,
            "_unusable": False,
            "settings": type("_S", (), {"concurrency": 1})(),
        })()

        class _BrokenStderr:
            def write(self, _s: str) -> int:
                raise OSError("broken pipe")
            def flush(self) -> None:
                raise OSError("broken pipe")

        with mock.patch.object(guard.sys, "stderr", _BrokenStderr()):
            rot_ok = asyncio.run(guard.rotate_warm_page(fake_cli, reason="mint_limit"))
        self.assertTrue(rot_ok["rotated"])
        self.assertTrue(old_p.closed)
        self.assertEqual(fake_cli._page.tag, "new")

        # 2b) rotate_warm_page new_page 异常分支：恢复队列且输出 new_page_error 日志
        import contextlib
        import io

        class _ErrContext:
            async def new_page(self):
                raise RuntimeError("page boom")

        old_p2 = _FakePage("old2")
        q2 = _FakeQueue(old_p2)
        err_cli = type("_CE", (), {
            "_context": _ErrContext(),
            "_page": old_p2,
            "_pages": [old_p2],
            "_page_queue": q2,
            "transport": _FakeTransport(old_p2),
            "_relaunch_gate": None,
            "_relaunch_lock": None,
            "_unusable": False,
            "settings": type("_S", (), {"concurrency": 1})(),
        })()
        err_out = io.StringIO()
        with contextlib.redirect_stderr(err_out):
            with self.assertRaises(RuntimeError):
                asyncio.run(guard.rotate_warm_page(err_cli, reason="age_limit"))
        self.assertEqual(q2.qsize(), 1)
        self.assertIn('"detail":"new_page_error"', err_out.getvalue())

        # 2c) 首次启动失败时清除顶层陈旧 page_* 字段并记录 SESSION_START_FAILED
        work_sf = self.root / "work_start_fail"
        jobs_sf = self.root / "jobs_start_fail.json"
        jobs_sf.write_text(json.dumps({"jobs": [{"job_id": "sf1", "prompt": "star", "model": "nano2", "count": 1}]}, ensure_ascii=False), encoding="utf-8")
        ledger_sf = self.root / "ledger_sf.json"
        rc_sfp, _, err_sfp = _run_cli(["plan", "--work-dir", str(work_sf), "--jobs-file", str(jobs_sf), "--ledger-path", str(ledger_sf), "--gflow-db", "none"])
        self.assertEqual(rc_sfp, 0, err_sfp)
        guard.atomic_write_json(work_sf / "flow_image_state.json", {
            "session_mode": "warm", "page_mints": 7, "page_rotations": 2, "page_age_sec": 120.0, "page_idle_sec": 5.0, "jobs": {},
        })
        with mock.patch.object(runner, "_image_session_mode", return_value="daemon"), \
             mock.patch.object(runner, "_start_image_session", side_effect=runner.VideoWarmSessionStartupError("daemon down", exit_code=guard.EXIT_HARD_BLOCK)):
            rc_sf, _, _ = _run_cli([
                "run", "--work-dir", str(work_sf), "--lock-path", str(self.lock),
                "--no-sleep", "--ledger-path", str(ledger_sf), "--gflow-db", "none",
            ])
        self.assertEqual(rc_sf, guard.EXIT_HARD_BLOCK)
        st_sf = json.loads((work_sf / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertIsNone(st_sf["page_mints"])
        self.assertIsNone(st_sf["page_rotations"])
        self.assertTrue(st_sf["page_telemetry_missing"])

        # 3) stop_video_daemon 拒绝非环回端点，并在 PID 复用/身份不匹配时绝不调用 _terminate_process_tree
        non_loop_state = self.root / "non_loop.json"
        non_loop_state.write_text(json.dumps({"pid": os.getpid(), "host": "10.0.0.5", "port": 12345, "token": "abc"}), encoding="utf-8")
        res_nl = video_runner.stop_video_daemon(non_loop_state, timeout_sec=1.0)
        self.assertFalse(res_nl["stopped"])
        self.assertFalse(res_nl["identity_verified"])

        stale_state = self.root / "stale_pid.json"
        stale_state.write_text(json.dumps({
            "pid": os.getpid(),  # 模拟当前存活但不是 flow_video_worker 的无关进程复用 PID
            "host": "127.0.0.1",
            "port": 1,  # RPC 必然失败
            "token": "deadtoken",
            "started_at": time.time() - 3600.0,
            "chrome_launch_id": "launch-xyz-999",
        }), encoding="utf-8")
        with mock.patch.object(video_runner, "_terminate_process_tree") as mock_kill:
            res_stale = video_runner.stop_video_daemon(stale_state, timeout_sec=0.5)
        self.assertFalse(res_stale["stopped"])
        self.assertFalse(res_stale["identity_verified"])
        mock_kill.assert_not_called()
        self.assertTrue(stale_state.is_file())  # 保留现场诊断

        # 4) heat_rest_due 强停回执失败时必须停机并返回 EXIT_HARD_BLOCK，且不得记录 last_heat_rest_ts
        work_hr = self.root / "work_heat_fail"
        jobs_hr = self.root / "jobs_heat_fail.json"
        jobs_hr.write_text(json.dumps({"jobs": [
            {"job_id": "hf1", "prompt": "moon", "model": "nano2", "count": 1},
        ]}, ensure_ascii=False), encoding="utf-8")
        ledger_hr = self.root / "ledger_hr.json"
        gov_hr = guard.TrafficGovernor(ledger_hr)
        gov_hr.record_event("image_t2i", "ep", "prev", 0.0, "OK", model="nano2", quota_pool="nano2_shared", recaptcha_tokens=1, request_sent=True, chrome_launch=False)
        rc_p, _, err_p = _run_cli(["plan", "--work-dir", str(work_hr), "--jobs-file", str(jobs_hr), "--ledger-path", str(ledger_hr), "--gflow-db", "none"])
        self.assertEqual(rc_p, 0, err_p)
        with mock.patch.object(runner, "_image_session_mode", return_value="daemon"), \
             mock.patch.object(runner, "stop_video_daemon", return_value={"ok": False, "stopped": False, "error": "PID mismatch"}):
            rc_hf, _, err_hf = _run_cli([
                "run", "--work-dir", str(work_hr), "--lock-path", str(self.lock),
                "--daily-heat-rest-every", "1", "--s2s-gap-sec", "0", "--finish-floor-sec", "0",
                "--min-gap-sec", "0", "--ledger-path", str(ledger_hr), "--gflow-db", "none",
            ])
        self.assertEqual(rc_hf, guard.EXIT_HARD_BLOCK)
        self.assertEqual(float(gov_hr.load().get("last_heat_rest_ts") or 0.0), 0.0)

        # 5) 进度看板展示 page_age_sec/page_idle_sec，无硬编码 /80，且缺页签时显示 N/A
        md_path = self.root / "progress_check.md"
        import flow_image_qc as qc
        qc.render_image_progress_md(
            {"jobs": [], "project_id": "p1"},
            {"session_mode": "daemon", "page_mints": None, "page_rotations": None, "page_age_sec": None, "page_idle_sec": None},
            {"daily_image_submits": 3, "image_daily_heat_rest_every": 0, "pools": {}},
            md_path,
        )
        md_txt = md_path.read_text(encoding="utf-8")
        self.assertNotIn("/80", md_txt)
        self.assertIn("heat_rest=off", md_txt)
        self.assertIn("page_mints=N/A", md_txt)
        self.assertIn("page_age_sec=N/A", md_txt)
        self.assertIn("page_idle_sec=N/A", md_txt)

    def test_v21_r2_p0_p1_safe_handle_stop_loopback_and_daemon_serve_rc(self) -> None:
        import subprocess
        import time
        from unittest import mock
        import flow_runner as video_runner

        # 1a) 活句柄 + state_path 缺失：必须真正通过句柄终止子进程，绝不能假阳性返回 stopped=True
        missing_state = self.root / "missing_daemon_state.json"
        real_proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            res_missing = video_runner.stop_video_daemon(
                missing_state,
                timeout_sec=5.0,
                proc=real_proc,
                expected_pid=real_proc.pid,
                expected_token="tok-missing",
                expected_launch_id="launch-missing",
            )
            self.assertTrue(res_missing["ok"])
            self.assertTrue(res_missing["stopped"])
            self.assertTrue(res_missing["identity_verified"])
            self.assertIsNotNone(real_proc.poll())
        finally:
            if real_proc.poll() is None:
                real_proc.kill()
                real_proc.wait(timeout=5)

        # 1b) 拒绝退出的活 mock 句柄 + state_path 缺失：绝不能把活进程误报为 stopped=True
        stubborn_proc = mock.MagicMock()
        stubborn_proc.pid = 424242
        stubborn_proc.poll.return_value = None
        stubborn_proc.wait.side_effect = subprocess.TimeoutExpired(cmd="py", timeout=0.1)
        with mock.patch.object(video_runner, "_terminate_popen_safely", return_value=False):
            res_stubborn = video_runner.stop_video_daemon(
                missing_state,
                timeout_sec=0.2,
                proc=stubborn_proc,
                expected_pid=424242,
            )
        self.assertFalse(res_stubborn["ok"])
        self.assertFalse(res_stubborn["stopped"])

        # 2) 活句柄 + state_path 已被新实例替换：必须终止本句柄且保留新实例 state_path
        replaced_state = self.root / "replaced_daemon_state.json"
        new_state_payload = {
            "pid": 999991,
            "host": "127.0.0.1",
            "port": 1,
            "token": "new-instance-token",
            "chrome_launch_id": "new-instance-launch",
            "started_at": time.time(),
        }
        replaced_state.write_text(json.dumps(new_state_payload), encoding="utf-8")
        real_proc2 = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            res_rep = video_runner.stop_video_daemon(
                replaced_state,
                timeout_sec=5.0,
                proc=real_proc2,
                expected_pid=real_proc2.pid,
                expected_token="old-instance-token",
                expected_launch_id="old-instance-launch",
            )
            self.assertTrue(res_rep["ok"])
            self.assertTrue(res_rep["stopped"])
            self.assertIsNotNone(real_proc2.poll())
            self.assertTrue(replaced_state.is_file())
            self.assertEqual(json.loads(replaced_state.read_text(encoding="utf-8"))["token"], "new-instance-token")
        finally:
            if real_proc2.poll() is None:
                real_proc2.kill()
                real_proc2.wait(timeout=5)

        # 3) 附着既有 daemon(proc=None) 收到普通 shutdown ACK 但进程未退且最终身份校验失败：必须拒绝强杀并保留 state
        attach_state = self.root / "attach_shutdown_ack.json"
        attach_state.write_text(json.dumps({
            "pid": os.getpid(),
            "host": "127.0.0.1",
            "port": 18888,
            "token": "attach-tok",
            "started_at": time.time() - 120.0,
            "chrome_launch_id": "attach-launch",
        }), encoding="utf-8")
        with mock.patch.object(video_runner, "_daemon_rpc", return_value={"ok": True, "stopping": True}), \
             mock.patch.object(video_runner, "_verify_daemon_process_identity", return_value=False), \
             mock.patch.object(video_runner, "_is_pid_alive", return_value=True):
            res_att = video_runner.stop_video_daemon(attach_state, timeout_sec=0.15)
        self.assertFalse(res_att["ok"])
        self.assertFalse(res_att["stopped"])
        self.assertFalse(res_att["identity_verified"])
        self.assertTrue(attach_state.is_file())

        # 4) 环回约束覆盖所有连接层：_daemon_rpc / probe_video_daemon (state & pong) / VideoDaemonSessionClient
        with self.assertRaises(ValueError):
            video_runner._daemon_rpc("192.168.1.9", 8888, "tok", {"op": "ping"})

        nl_state = self.root / "probe_non_loopback.json"
        nl_state.write_text(json.dumps({
            "pid": os.getpid(), "host": "192.168.1.9", "port": 8888, "token": "tok",
        }), encoding="utf-8")
        with mock.patch.object(video_runner, "_daemon_rpc") as mock_rpc:
            self.assertIsNone(video_runner.probe_video_daemon(nl_state))
            mock_rpc.assert_not_called()

        lp_state = self.root / "probe_pong_non_loopback.json"
        lp_state.write_text(json.dumps({
            "pid": os.getpid(), "host": "127.0.0.1", "port": 8888, "token": "tok",
        }), encoding="utf-8")
        with mock.patch.object(
            video_runner,
            "_daemon_rpc",
            return_value={"ok": True, "event": "pong", "healthy": True, "host": "10.0.0.5", "port": 8888},
        ):
            self.assertIsNone(video_runner.probe_video_daemon(lp_state))
        # pong 试图篡改环回 host (127.0.0.1 -> 127.0.0.2) 或 port (8888 -> 9999) 也必须被拒绝
        with mock.patch.object(
            video_runner,
            "_daemon_rpc",
            return_value={"ok": True, "event": "pong", "healthy": True, "host": "127.0.0.2", "port": 8888},
        ):
            self.assertIsNone(video_runner.probe_video_daemon(lp_state))
        with mock.patch.object(
            video_runner,
            "_daemon_rpc",
            return_value={"ok": True, "event": "pong", "healthy": True, "host": "127.0.0.1", "port": 9999},
        ):
            self.assertIsNone(video_runner.probe_video_daemon(lp_state))

        with self.assertRaises(ValueError):
            video_runner.VideoDaemonSessionClient(
                state_path=lp_state, host="192.168.1.9", port=8888, token="tok", pid=1234,
            )

        # 5) cmd_daemon_serve 收到停止信号且 stop_video_daemon 失败时必须返回 EXIT_HARD_BLOCK（绝不返回 0）
        serve_args = video_runner.build_parser().parse_args([
            "daemon", "serve", "--daemon-state-file", str(self.root / "serve_fail.json"),
            "--ledger-path", str(self.root / "serve_ledger.json"),
            "--lock-path", str(self.lock),
            "--worker-mock-ipc",
        ])
        fake_serve_proc = mock.MagicMock()
        fake_serve_proc.pid = 51515
        fake_serve_proc.poll.return_value = None
        fake_serve_proc.wait.side_effect = [KeyboardInterrupt(), subprocess.TimeoutExpired(cmd="py", timeout=5.0)]
        with mock.patch.object(video_runner, "probe_video_daemon", return_value=None), \
             mock.patch.object(video_runner, "_worker_python", return_value=sys.executable), \
             mock.patch.object(video_runner, "_launch_video_daemon", return_value=(fake_serve_proc, {
                 "host": "127.0.0.1", "port": 18899, "token": "serve-tok", "pid": 51515, "chrome_launch_id": "lid-serve",
             })), \
             mock.patch.object(video_runner, "stop_video_daemon", return_value={"ok": False, "stopped": False, "error": "refused"}):
            rc_serve = video_runner.cmd_daemon_serve(serve_args)
        self.assertEqual(rc_serve, guard.EXIT_HARD_BLOCK)

    def test_v21_r2_p1_2_p1_3_positional_names_dirs_homonyms_overwrite_and_post_restore(self) -> None:
        # 1) 中间空显示名占位不得塌陷，必须按位置配对传给 CLI
        jobs_pos_file = self.root / "jobs_pos.json"
        jobs_pos_file.write_text(json.dumps({"jobs": [{
            "job_id": "pos1",
            "prompt": "two characters",
            "model": "nano2",
            "reference_entities": ["ent-1", "ent-2"],
            "reference_entity_names": ["", "Alice"],
        }]}, ensure_ascii=False), encoding="utf-8")
        loaded_pos, _ = adapters.load_generic_jobs(jobs_pos_file, self.root / "pos_out")
        self.assertEqual(loaded_pos[0]["reference_entity_names"], ["", "Alice"])
        ok_pos, errs_pos, waved_pos = adapters.validate_and_wave_jobs(loaded_pos)
        self.assertTrue(ok_pos, errs_pos)
        self.assertEqual(waved_pos[0]["reference_entity_names"], ["", "Alice"])
        cli_args_pos = runner._build_gflow_image_args(waved_pos[0], "nano2", project_id="proj-pos")
        name_vals = [cli_args_pos[i + 1] for i, tok in enumerate(cli_args_pos) if tok == "--reference-entity-name"]
        self.assertEqual(name_vals, ["", "Alice"])

        # 2) 多级嵌套非肖像目录（如 scenes/act1/Anna.png）必须被识别并保留，不得误删
        nested_scene = _make_pattern_png(self.root / "scenes" / "act1" / "Anna.png", "a")
        nested_bg = _make_pattern_png(self.root / "backgrounds" / "ep01" / "sub" / "Anna.png", "b")
        self.assertTrue(adapters._is_non_portrait_ref_path(nested_scene))
        self.assertTrue(adapters._is_non_portrait_ref_path(nested_bg))
        reg_nested = [{"entity_id": "ent-anna", "role_key": "R1", "display_name": "Anna", "names": ["Anna"], "project_id": "p1", "local_paths": [], "sha256s": []}]
        dedup_nested = adapters.dedupe_character_local_refs(
            [{"job_id": "j_nest", "prompt": "@Anna stands", "refs": [str(nested_scene), str(nested_bg)], "meta": {}}],
            character_registry=reg_nested,
            target_project_id="p1",
            emit_log=False,
        )
        self.assertEqual(dedup_nested[0]["refs"], [str(nested_scene), str(nested_bg)])

        # 3) 同名多实体歧义消歧：不得自动删除本地肖像，并记录 ambiguous_character_names
        sam_p1 = _make_pattern_png(self.root / "portraits" / "Sam.png", "c")
        sam_p2 = _make_pattern_png(self.root / "portraits" / "Sam_alt.png", "d")
        reg_homonym = [
            {"entity_id": "ent-sam-1", "role_key": "R_SAM1", "display_name": "Sam", "names": ["Sam"], "project_id": "p1", "local_paths": [str(sam_p1)], "sha256s": [adapters.sha256_file(sam_p1)]},
            {"entity_id": "ent-sam-2", "role_key": "R_SAM2", "display_name": "Sam", "names": ["Sam"], "project_id": "p1", "local_paths": [str(sam_p2)], "sha256s": [adapters.sha256_file(sam_p2)]},
        ]
        dedup_hom = adapters.dedupe_character_local_refs(
            [{"job_id": "j_hom", "prompt": "@Sam looks back", "refs": [str(sam_p1)], "meta": {}}],
            character_registry=reg_homonym,
            target_project_id="p1",
            emit_log=False,
        )
        self.assertEqual(dedup_hom[0]["refs"], [str(sam_p1)])
        self.assertIn("Sam", dedup_hom[0]["meta"].get("ambiguous_character_names") or [])

        # 4) 同项目续跑覆盖原文件后，必须使 plan 缓存的 UUID 失效并回落本地上传（est_uploads=1）
        proj_ov = "11111111-2222-3333-4444-555555555555"
        uid_ov = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        ov_ref = _make_pattern_png(self.root / "ov_ref.png", "a")
        ov_sha_old = adapters.sha256_file(ov_ref)
        db_ov = self.root / "ov_gflow.db"
        self._create_mock_gflow_db(db_ov, [
            ("default", proj_ov, uid_ov, "image", "ready", json.dumps({"display_name": "ov_ref"}), str(ov_ref), None, "a-ov-1", "2026-12-06T09:00:00Z", ov_sha_old),
        ])
        work_ov = self.root / "work_ov"
        jobs_ov = self.root / "jobs_ov.json"
        jobs_ov.write_text(json.dumps({"jobs": [
            {"job_id": "j_ov", "prompt": "castle", "model": "nano2", "refs": [str(ov_ref)]},
        ]}, ensure_ascii=False), encoding="utf-8")
        base_ov = ["--project-id", proj_ov, "--profile", "default", "--gflow-db", str(db_ov), "--ledger-path", str(self.root / "ov_ledger.json")]
        rc_p, _, err_p = _run_cli(["plan", "--work-dir", str(work_ov), "--jobs-file", str(jobs_ov), *base_ov])
        self.assertEqual(rc_p, 0, err_p)
        plan_ov = json.loads((work_ov / "flow_image_plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan_ov["jobs"][0]["refs"], [uid_ov])  # plan 阶段确实复用了 UUID
        # 覆盖原文件为新像素内容
        _make_pattern_png(ov_ref, "d")
        rc_d, out_d, err_d = _run_cli(["run", "--work-dir", str(work_ov), "--dry-run", *base_ov])
        self.assertEqual(rc_d, 0, err_d)
        dry_ov = json.loads(out_d)["jobs"][0]
        self.assertEqual(dry_ov["est_uploads"], 1)
        self.assertNotIn(uid_ov, dry_ov["gflow_args"])
        self.assertIn(str(ov_ref.resolve()), dry_ov["gflow_args"])

        # 5) 恢复本地引用后的输入复检：缺文件拦截 + 超模型 ref_cap 拦截
        anna_p = _make_pattern_png(self.root / "restore_anna.png", "a")
        s1 = _make_pattern_png(self.root / "restore_s1.png", "b")
        s2 = _make_pattern_png(self.root / "restore_s2.png", "c")
        s3 = _make_pattern_png(self.root / "restore_s3.png", "d")
        reg_rest = self.root / "reg_restore.json"
        reg_rest.write_text(json.dumps({
            "characters": [{"name": "Anna", "entity_id": "ent-anna-r", "project_id": proj_ov, "portrait_path": str(anna_p)}]
        }, ensure_ascii=False), encoding="utf-8")
        work_rest = self.root / "work_rest"
        jobs_rest = self.root / "jobs_rest.json"
        # nano2-lite 上限 3（refs + entities 总计）：plan 去重 Anna 后为 2 refs + 1 entity = 3 通过，run --keep-character-local-refs 恢复后变 3 refs + 1 entity = 4 必须拦截
        jobs_rest.write_text(json.dumps({"jobs": [
            {"job_id": "j_cap", "prompt": "scene with portrait", "model": "nano2-lite",
             "reference_entities": ["ent-anna-r"], "reference_entity_names": ["Anna"],
             "refs": [str(anna_p), str(s1), str(s2)]},
        ]}, ensure_ascii=False), encoding="utf-8")
        base_r = ["--project-id", proj_ov, "--character-registry", str(reg_rest), "--gflow-db", "none", "--ledger-path", str(self.root / "rest_ledger.json")]
        rc_rp, out_rp, err_rp = _run_cli(["plan", "--work-dir", str(work_rest), "--jobs-file", str(jobs_rest), *base_r])
        self.assertEqual(rc_rp, 0, f"{out_rp}\n{err_rp}")
        # 5a) 恢复后超 ref_cap=3 拦截
        rc_cap, _, err_cap = _run_cli(["run", "--work-dir", str(work_rest), "--dry-run", "--keep-character-local-refs", *base_r])
        self.assertEqual(rc_cap, guard.EXIT_VALIDATION_ERROR)
        self.assertIn("超过", err_cap)
        # 5b) 删除已去重本地肖像后再恢复：缺失文件拦截
        anna_p.unlink()
        rc_miss, _, err_miss = _run_cli(["run", "--work-dir", str(work_rest), "--dry-run", "--keep-character-local-refs", *base_r])
        self.assertEqual(rc_miss, guard.EXIT_VALIDATION_ERROR)
        self.assertIn("不存在", err_miss)

    def test_v21_r2_p1_4_p1_5_strict_media_index_missing_ret_pid_and_pure_uuid_same_image(self) -> None:
        from unittest import mock
        proj = "22222222-3333-4444-5555-666666666666"
        uid_good = "11111111-aaaa-bbbb-cccc-111111111111"
        uid_empty_prof = "22222222-aaaa-bbbb-cccc-222222222222"
        uid_no_sha = "33333333-aaaa-bbbb-cccc-333333333333"
        img_good = _make_pattern_png(self.root / "strict_good.png", "a")
        img_empty = _make_pattern_png(self.root / "strict_empty.png", "b")
        img_nosha = _make_pattern_png(self.root / "strict_nosha.png", "c")

        # 1) _prepare_runtime_media_map: 指定 expected_profile 时拒绝空 profile，拒绝缺 status==DONE 或缺条目级 project_id 的 extra_map
        fake_state = {
            "jobs": {
                "j_work": {"status": "DONE", "project_id": proj, "profile": "work", "out_file": str(img_good), "media_id": uid_good, "sha256": adapters.sha256_file(img_good)},
                "j_empty_prof": {"status": "DONE", "project_id": proj, "profile": "", "out_file": str(img_empty), "media_id": uid_empty_prof, "sha256": adapters.sha256_file(img_empty)},
            }
        }
        bad_extra = {
            "project_id": proj,  # 仅外层有 project_id，条目级缺失或非 DONE 必须拒绝
            "jobs": {
                "j_no_status": {"project_id": proj, "profile": "work", "out_file": str(img_nosha), "media_id": uid_no_sha, "sha256": adapters.sha256_file(img_nosha)},
                "j_no_pid": {"status": "DONE", "profile": "work", "out_file": str(img_nosha), "media_id": uid_no_sha, "sha256": adapters.sha256_file(img_nosha)},
            },
        }
        rt_map = runner._prepare_runtime_media_map(fake_state, bad_extra, proj, expected_profile="work")
        self.assertIn("state::j_work", rt_map["jobs"])
        self.assertNotIn("state::j_empty_prof", rt_map["jobs"])
        self.assertFalse(any("j_no_status" in k or "j_no_pid" in k for k in rt_map["jobs"]))

        # 2) load_gflow_db_project_media_map: SDK eff_profile="work" 时绝不回退到 DB 唯一 profile="personal"；且跳过无有效 SHA-256 的行
        db_strict = self.root / "strict_gflow.db"
        self._create_mock_gflow_db(db_strict, [
            ("personal", proj, uid_good, "image", "ready", json.dumps({"display_name": "good"}), str(img_good), None, "a-p1", "2026-12-06T09:00:00Z", adapters.sha256_file(img_good)),
            ("personal", proj, uid_no_sha, "image", "ready", json.dumps({"display_name": "nosha"}), str(img_nosha), None, "a-p2", "2026-12-06T09:01:00Z", ""),
        ])
        with mock.patch.object(adapters, "resolve_effective_gflow_profile", return_value="work"):
            m_wrong = adapters.load_gflow_db_project_media_map(proj, db_path=db_strict)
        self.assertEqual(m_wrong.get("entries") or [], [])
        self.assertEqual(m_wrong.get("sha256_map") or {}, {})

        m_pers = adapters.load_gflow_db_project_media_map(proj, db_path=db_strict, profile="personal")
        self.assertIn(adapters.sha256_file(img_good).lower(), m_pers["sha256_map"])
        self.assertNotIn(str(img_nosha), m_pers["map"])  # 无有效 sha256 的 DB 行被跳过

        # 3) Worker 回传 ok=True 但缺失 project_id 时必须拦截待对账，不得归档为 DONE
        work_mpid = self.root / "work_mpid"
        jobs_mpid = self.root / "jobs_mpid.json"
        jobs_mpid.write_text(json.dumps({"jobs": [
            {"job_id": "j_mpid", "prompt": "sunrise", "model": "nano2", "count": 1},
        ]}, ensure_ascii=False), encoding="utf-8")
        led_mpid = self.root / "led_mpid.json"
        rc_mp, _, err_mp = _run_cli(["plan", "--work-dir", str(work_mpid), "--jobs-file", str(jobs_mpid), "--project-id", proj, "--gflow-db", "none", "--ledger-path", str(led_mpid)])
        self.assertEqual(rc_mp, 0, err_mp)

        fake_out = _make_pattern_png(work_mpid / "out" / "j_mpid.png", "a")
        fake_worker_mp = mock.MagicMock()
        fake_worker_mp.pid = 77777
        fake_worker_mp.jobs_run = 0
        fake_worker_mp.already_running = False
        fake_worker_mp.chrome_launch_id = "lid-mp"
        fake_worker_mp.generate.return_value = {
            "ok": True, "exit_code": 0,
            "profile": runner.resolve_effective_gflow_profile("") or "default",
            "project_id": "",  # 故意缺失 project_id
            "images": [str(fake_out)], "media_ids": ["99999999-1111-2222-3333-444444444444"],
            "upload_tokens": 0, "uploads_sent": False, "upload_uncertain": False,
        }
        with mock.patch.object(runner, "_start_image_session", return_value=fake_worker_mp):
            rc_run_mp, _, _ = _run_cli([
                "run", "--work-dir", str(work_mpid), "--session-mode", "warm", "--lock-path", str(self.lock),
                "--no-sleep", "--project-id", proj, "--gflow-db", "none", "--ledger-path", str(led_mpid),
            ])
        self.assertNotEqual(rc_run_mp, 0)
        st_mp = json.loads((work_mpid / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st_mp["jobs"]["j_mpid"]["status"], "IN_FLIGHT_UNCERTAIN")
        self.assertEqual(st_mp["jobs"]["j_mpid"]["next_action"], "reconcile")

        # 4) 纯 UUID 任务的 Same Image 反查：
        # 4a) 主动反查 gflow.db 登记哈希命中 SAME_IMAGE_SUSPECT
        uid_ref = "44444444-5555-6666-7777-888888888888"
        orig_img = _make_pattern_png(self.root / "uuid_orig.png", "a")
        orig_sha = adapters.sha256_file(orig_img)
        db_uuid = self.root / "uuid_same_img.db"
        self._create_mock_gflow_db(db_uuid, [
            ("default", proj, uid_ref, "image", "ready", json.dumps({"display_name": "orig"}), str(orig_img), None, "a-u1", "2026-12-06T09:00:00Z", orig_sha),
        ])
        work_si = self.root / "work_uuid_si"
        jobs_si = self.root / "jobs_uuid_si.json"
        jobs_si.write_text(json.dumps({"jobs": [
            {"job_id": "j_uuid_hit", "prompt": "edit", "model": "nano2", "count": 1, "refs": [uid_ref]},
            {"job_id": "j_uuid_stale", "prompt": "edit 2", "model": "nano2", "count": 1, "refs": [uid_ref]},
        ]}, ensure_ascii=False), encoding="utf-8")
        led_si = self.root / "led_uuid_si.json"
        base_si = ["--project-id", proj, "--profile", "default", "--gflow-db", str(db_uuid), "--ledger-path", str(led_si)]
        rc_sp, _, err_sp = _run_cli(["plan", "--work-dir", str(work_si), "--jobs-file", str(jobs_si), *base_si])
        self.assertEqual(rc_sp, 0, err_sp)

        same_out = work_si / "out" / "j_uuid_hit.png"
        same_out.parent.mkdir(parents=True, exist_ok=True)
        same_out.write_bytes(orig_img.read_bytes())  # 与 DB 登记原图字节一致，但不同 media_id
        fake_w_hit = mock.MagicMock(pid=88881, jobs_run=0, already_running=False, chrome_launch_id="lid-si1")
        fake_w_hit.generate.return_value = {
            "ok": True, "exit_code": 0, "profile": "default", "project_id": proj,
            "images": [str(same_out)], "media_ids": ["55555555-6666-7777-8888-999999999999"],
            "upload_tokens": 0, "uploads_sent": False, "upload_uncertain": False,
        }
        with mock.patch.object(runner, "_start_image_session", return_value=fake_w_hit):
            rc_hit, _, _ = _run_cli([
                "run", "--work-dir", str(work_si), "--session-mode", "warm", "--lock-path", str(self.lock),
                "--no-sleep", "--jobs", "j_uuid_hit", *base_si,
            ])
        self.assertEqual(rc_hit, guard.EXIT_SAME_IMAGE)
        st_si = json.loads((work_si / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st_si["jobs"]["j_uuid_hit"]["status"], "SAME_IMAGE_SUSPECT")

        # 4b) 磁盘上 DB 登记路径被覆盖成新内容（与输出图相同，但与 DB 登记 SHA-256 不符）：不得被过期本地副本错拦，并记录 stale_local_copy_sha256_mismatch
        new_gen_img = _make_pattern_png(work_si / "out" / "j_uuid_stale.png", "d")
        orig_img.write_bytes(new_gen_img.read_bytes())  # 覆盖原路径，使其哈希不再匹配 DB 登记的 orig_sha
        fake_w_stale = mock.MagicMock(pid=88882, jobs_run=0, already_running=False, chrome_launch_id="lid-si2")
        fake_w_stale.generate.return_value = {
            "ok": True, "exit_code": 0, "profile": "default", "project_id": proj,
            "images": [str(new_gen_img)], "media_ids": ["66666666-7777-8888-9999-aaaaaaaaaaaa"],
            "upload_tokens": 0, "uploads_sent": False, "upload_uncertain": False,
        }
        with mock.patch.object(runner, "_start_image_session", return_value=fake_w_stale):
            rc_stale, _, err_stale = _run_cli([
                "run", "--work-dir", str(work_si), "--session-mode", "warm", "--lock-path", str(self.lock),
                "--no-sleep", "--jobs", "j_uuid_stale", *base_si,
            ])
        self.assertEqual(rc_stale, 0, err_stale)
        st_si2 = json.loads((work_si / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st_si2["jobs"]["j_uuid_stale"]["status"], "DONE")
        unver = st_si2["jobs"]["j_uuid_stale"].get("same_image", {}).get("unverifiable_refs") or []
        self.assertIn(f"stale_local_copy_sha256_mismatch:{uid_ref}", unver)

    def test_v21_r2_p1_6_p1_7_p2_1_p2_2_worker_upload_proxy_video_slots_tokens_and_telemetry(self) -> None:
        import asyncio
        import dataclasses
        import io
        import time
        from unittest import mock
        import flow_runner as video_runner
        import flow_session_worker as session_worker
        import flow_video_worker as video_worker

        # 1) 真实 flow_session_worker._handle_generate + _UploadTrackingClientProxy 三条实测路径（零 Chrome / 零网络）
        @dataclasses.dataclass
        class _FakeImageRef:
            name: str

        @dataclasses.dataclass
        class _FakeProjectInfo:
            project_id: str
            title: str = ""

        @dataclasses.dataclass
        class _FakeReq:
            prompt: str
            aspect: str
            model: str
            refs: tuple[Any, ...] = ()
            ref_paths: tuple[Path, ...] = ()
            reference_entities: tuple[str, ...] = ()
            reference_entity_names: tuple[str, ...] = ()
            count: int = 1
            ui_mode: Any = None

        @dataclasses.dataclass
        class _FakeImg:
            media_name: str

        class _FakeRefNotFound(Exception):
            pass

        class _FakeBrowserClosed(Exception):
            pass

        class _FakeRelaunchFailed(Exception):
            pass

        class _FakeOpKind:
            I2I = mock.MagicMock(value="i2i")
            T2I = mock.MagicMock(value="t2i")

        local_ref_w = _make_pattern_png(self.root / "worker_ref.png", "a")
        out_w = self.root / "worker_out.png"

        def _make_fake_rt(gen_reusing_fn: Any) -> dict[str, Any]:
            return {
                "Model": mock.MagicMock(from_cli=lambda v: v),
                "Aspect": mock.MagicMock(from_cli=lambda v: v),
                "UiMode": lambda v: v,
                "ImageRef": _FakeImageRef,
                "ProjectInfo": _FakeProjectInfo,
                "GenerateImageRequest": _FakeReq,
                "_classify_ref": lambda s: _FakeImageRef(s) if guard.is_media_uuid(s) else Path(s),
                "_enrich_uuid_refs": lambda refs, prof, project_id="": list(refs),
                "resolve_and_apply": mock.AsyncMock(side_effect=lambda c, req, **kw: req),
                "wire_refresh_resolver": lambda c, **kw: None,
                "generate_reusing_uploads": gen_reusing_fn,
                "_record_generated_images_safe": lambda *a, **kw: None,
                "record_failed_operation_safe": lambda *a, **kw: None,
                "record_undownloaded_images_safe": lambda *a, **kw: [],
                "numbered_path": lambda p, i: p.with_name(f"{p.stem}_{i}{p.suffix}"),
                "OperationKind": _FakeOpKind,
                "BrowserSessionClosedError": _FakeBrowserClosed,
                "RelaunchFailed": _FakeRelaunchFailed,
                "logger": mock.MagicMock(),
            }

        class _FakeClient:
            def __init__(self, *, fail_upload: bool = False, ref_not_found_once: bool = False) -> None:
                self.fail_upload = fail_upload
                self.ref_not_found_once = ref_not_found_once
                self.gen_calls = 0

            async def upload_reference_in_place(self, project_id: str, path: Path) -> _FakeImageRef:
                if self.fail_upload:
                    raise RuntimeError("socket reset during upload")
                return _FakeImageRef("aaaaaaaa-1111-2222-3333-444444444444")

            async def generate_image(self, *, project_id: str, req: _FakeReq, **kw: Any) -> _FakeImg:
                self.gen_calls += 1
                if self.ref_not_found_once and self.gen_calls == 1:
                    raise _FakeRefNotFound("cached ref vanished")
                return _FakeImg("bbbbbbbb-1111-2222-3333-444444444444")

            async def download_image(self, img: _FakeImg, target: Path) -> Path:
                _make_pattern_png(target, "b")
                return target

        async def _reusing_normal(tracked_client: Any, req: _FakeReq, *, generate: Any, **kw: Any) -> tuple[Any, _FakeReq]:
            uploaded = []
            for p in req.ref_paths:
                uploaded.append(await tracked_client.upload_reference_in_place(kw["project"].project_id, p))
            final_req = dataclasses.replace(req, refs=tuple(list(req.refs) + uploaded), ref_paths=())
            return await generate(final_req), final_req

        async def _reusing_with_reupload(tracked_client: Any, req: _FakeReq, *, generate: Any, **kw: Any) -> tuple[Any, _FakeReq]:
            # 首轮命中缓存（未上传），generate 抛 ReferenceNotFoundError 后触发真实补传 1 次
            cached_req = dataclasses.replace(req, refs=tuple(list(req.refs) + [_FakeImageRef("cccccccc-1111-2222-3333-444444444444")]), ref_paths=())
            try:
                return await generate(cached_req), cached_req
            except _FakeRefNotFound:
                reuploaded = [await tracked_client.upload_reference_in_place(kw["project"].project_id, p) for p in req.ref_paths]
                retry_req = dataclasses.replace(req, refs=tuple(reuploaded), ref_paths=())
                return await generate(retry_req), retry_req

        fake_recorder = mock.MagicMock()
        base_cmd = {
            "job_id": "w1", "mode": "i2i", "prompt": "hero", "model": "nano2", "aspect": "16:9", "count": 1,
            "refs": [str(local_ref_w)], "project_id": "proj-w", "output_file": str(out_w),
            "reference_entities": ["ent-1", "ent-2"], "reference_entity_names": ["", "Alice"],
        }

        with mock.patch.object(session_worker, "_exit_code_for_exception", return_value=1), \
             mock.patch.object(session_worker, "_determine_request_sent", return_value=False), \
             mock.patch.object(session_worker, "worker_error_fields", return_value={"error_code": "ERR"}):
            # 1a) 真实 in-place 上传成功
            res_ok, dead_ok = asyncio.run(session_worker._handle_generate(
                base_cmd, client=_FakeClient(), recorder=fake_recorder, profile_name="default",
                profile_dir=self.root, default_out_dir=self.root, rt=_make_fake_rt(_reusing_normal),
            ))
            self.assertTrue(res_ok["ok"])
            self.assertFalse(dead_ok)
            self.assertEqual(res_ok["upload_tokens"], 1)
            self.assertTrue(res_ok["uploads_sent"])
            self.assertFalse(res_ok["upload_uncertain"])
            self.assertEqual(res_ok["in_place_uploads_succeeded"], 1)

            # 1b) 上传中途抛网络异常：记入 upload_tokens=1, uploads_sent=False, upload_uncertain=True
            res_fail, _ = asyncio.run(session_worker._handle_generate(
                base_cmd, client=_FakeClient(fail_upload=True), recorder=fake_recorder, profile_name="default",
                profile_dir=self.root, default_out_dir=self.root, rt=_make_fake_rt(_reusing_normal),
            ))
            self.assertFalse(res_fail["ok"])
            self.assertEqual(res_fail["upload_tokens"], 1)
            self.assertFalse(res_fail["uploads_sent"])
            self.assertTrue(res_fail["upload_uncertain"])

            # 1c) ReferenceNotFoundError 触发重传：准确计量 1 次补传
            res_reup, _ = asyncio.run(session_worker._handle_generate(
                base_cmd, client=_FakeClient(ref_not_found_once=True), recorder=fake_recorder, profile_name="default",
                profile_dir=self.root, default_out_dir=self.root, rt=_make_fake_rt(_reusing_with_reupload),
            ))
            self.assertTrue(res_reup["ok"])
            self.assertEqual(res_reup["upload_tokens"], 1)
            self.assertTrue(res_reup["uploads_sent"])
            self.assertFalse(res_reup["upload_uncertain"])

        # 2) P1-7: 严格 8-4-4-4-12 UUID 校验 + 视频 reference_images 拒绝 UUID
        valid_uid = "a1b2c3d4-e5f6-4789-abcd-ef0123456789"
        self.assertTrue(guard.is_media_uuid(valid_uid))
        self.assertFalse(guard.is_media_uuid("abcd-1234-ef56"))
        self.assertFalse(guard.is_media_uuid("a1b2c3d4-e5f6-4789-abcd-ef01234567890"))
        self.assertFalse(guard.is_media_uuid("g1b2c3d4-e5f6-4789-abcd-ef0123456789"))

        loc_cnt, bad_uuids = guard.classify_video_media_inputs(
            start_image=valid_uid, end_image=valid_uid, reference_images=[valid_uid, str(local_ref_w)],
        )
        self.assertEqual(loc_cnt, 1)
        self.assertEqual(bad_uuids, [valid_uid])

        with self.assertRaises(ValueError):
            video_runner._gflow_args_to_video_worker_payload(
                "v1", ["video", "r2v", "prompt", "--ref", valid_uid], self.root,
            )
        mock_v_res, _ = video_worker._handle_mock_generate_video({"job_id": "v1", "reference_images": [valid_uid]}, self.root)
        self.assertFalse(mock_v_res["ok"])
        self.assertFalse(mock_v_res["request_sent"])
        self.assertEqual(mock_v_res["upload_tokens"], 0)
        self.assertEqual(video_worker._compute_upload_tokens({"start_image": valid_uid, "end_image": valid_uid}), 0)

        # flow_runner.cmd_run 预检拦截带 UUID --ref 的视频任务（覆盖 --dry-run，零启动）
        vid_proj = self.root / "vid_proj_bad_ref"
        vid_paths = video_runner.resolve_episode_paths(vid_proj, "ep01")
        Path(vid_paths["plan_path"]).parent.mkdir(parents=True, exist_ok=True)
        Path(vid_paths["plan_path"]).write_text(json.dumps({
            "version": 1, "created_at": "2026-12-06T00:00:00Z", "episode": "ep01", "profile": "",
            "jobs": [{
                "segment_id": "S01", "wave_id": 1, "subcmd": "r2v", "prompt": "walk", "model_alias": "veo31-fast",
                "gflow_args": ["video", "r2v", "walk", "--ref", valid_uid],
                "out_file": str(vid_proj / "S01.mp4"),
            }],
        }, ensure_ascii=False), encoding="utf-8")
        vid_args = video_runner.build_parser().parse_args([
            "run", "--project-root", str(vid_proj), "--episode", "ep01", "--dry-run",
            "--ledger-path", str(self.root / "vid_led.json"),
        ])
        rc_vbad = video_runner.cmd_run(vid_args)
        self.assertEqual(rc_vbad, guard.EXIT_VALIDATION_ERROR)

        # 3) P2-1: 显式 submit_tokens 优先于旧 recaptcha_tokens=0 + 极短剩余窗口等待不归零
        ev_compat = {"outcome": "FAILED", "recaptcha_tokens": 0, "submit_tokens": 1}
        self.assertFalse(guard._is_local_unsubmitted_event(ev_compat))
        self.assertEqual(guard._event_submit_tokens(ev_compat), 1)

        led_prec = self.root / "led_prec.json"
        gov_prec = guard.TrafficGovernor(led_prec)
        pol_prec = guard.TrafficPolicy(
            min_gap_sec=0.0, image_min_gap_sec=0.0, image_s2s_gap_sec=0.0, image_finish_floor_sec=0.0,
            max_recaptcha_per_window=1, cross_modal_cooldown_sec=0.0, max_per_hour=100, image_max_per_hour=100,
        )
        now_t = 1_800_000_000.0
        # 599.98s 前的 1 次提交 -> 剩余 0.02s 仍未出 600s 窗，必须返回 allowed=False 且 wait_sec > 0.0
        data_p = gov_prec.load()
        data_p["events"].append({
            "ts": now_t - 599.98, "submit_start_ts": now_t - 599.98, "action": "image_t2i",
            "outcome": "OK", "model": "nano2", "quota_pool": "nano2_shared",
            "submit_tokens": 1, "recaptcha_tokens": 1, "upload_tokens": 0, "request_sent": True,
        })
        gov_prec.save(data_p)
        with mock.patch.object(guard.time, "time", return_value=now_t):
            ok_ip, wait_ip, _, _, _ = gov_prec.check_image_pre_submit("image_t2i", "nano2", pol_prec, count=1)
            ok_vp, wait_vp, _, _ = gov_prec.check_pre_submit("t2v", 0, pol_prec, est_uploads=0)
        self.assertFalse(ok_ip)
        self.assertGreater(wait_ip, 0.0)
        self.assertFalse(ok_vp)
        self.assertGreater(wait_vp, 0.0)

        # 4) P2-2: 同模式新会话缺页签回执清旧值 + 已关闭 StringIO stderr 不抛 ValueError
        st_tel: dict[str, Any] = {
            "session_mode": "warm", "page_mints": 7, "page_rotations": 2,
            "page_age_sec": 1234.5, "page_idle_sec": 55.0, "page_telemetry_missing": False,
        }
        runner._record_state_page_telemetry(
            st_tel,
            {"session_mode": "warm", "page_mints": None, "page_rotations": None, "page_age_sec": None, "page_idle_sec": None, "page_telemetry_missing": True},
            clear_missing=True,
        )
        self.assertIsNone(st_tel["page_mints"])
        self.assertIsNone(st_tel["page_age_sec"])
        self.assertTrue(st_tel["page_telemetry_missing"])

        closed_err = io.StringIO()
        closed_err.close()
        fake_page_client = mock.MagicMock()
        fake_page_client._page_mints = 9
        fake_page_client._page_rotations = 0
        fake_page_client._page_created_at = time.monotonic() - 100.0
        fake_page_client._last_page_activity_at = time.monotonic() - 5.0
        fake_page_client._reset_page = mock.AsyncMock()
        with mock.patch.object(sys, "stderr", closed_err):
            rot_res = asyncio.run(guard.rotate_warm_page(fake_page_client, "test_closed_stderr"))
        self.assertIsInstance(rot_res, dict)

    def test_v21_r4_p0_p1_1_attached_stop_posix_state_order_and_loopback(self) -> None:
        import argparse as _ap
        import asyncio
        import contextlib as _ctx
        import signal
        from unittest import mock
        import flow_runner as video_runner
        import flow_video_worker as video_worker

        # 1) P0: 附着已知实例 (proc=None + expected_pid/token/launch_id) 缺 state 必须返回 ok=False, stopped=False, identity_verified=False
        missing_st = self.root / "r4_missing_attached.json"
        for kw in (
            {"expected_pid": os.getpid()},
            {"expected_token": "tok-known"},
            {"expected_launch_id": "lid-known"},
        ):
            r_miss = video_runner.stop_video_daemon(missing_st, proc=None, **kw)
            self.assertFalse(r_miss["ok"], kw)
            self.assertFalse(r_miss["stopped"], kw)
            self.assertFalse(r_miss["identity_verified"], kw)

        att_client = video_runner.VideoDaemonSessionClient(
            state_path=missing_st, host="localhost", port=18801, token="tok-att",
            pid=os.getpid(), already_running=True, chrome_launch_id="lid-att", proc=None,
        )
        self.assertEqual(att_client.host, "127.0.0.1")
        close_rec = att_client.close(force_stop=True)
        self.assertIsNotNone(close_rec)
        self.assertFalse(close_rec["ok"])
        self.assertFalse(close_rec["stopped"])
        self.assertFalse(close_rec["identity_verified"])

        # 裸 CLI daemon stop（无预期实例标识）缺 state 仍返回 ok=True, stopped=True, was_running=False
        bare_stop = video_runner.stop_video_daemon(missing_st)
        self.assertTrue(bare_stop["ok"])
        self.assertTrue(bare_stop["stopped"])
        self.assertFalse(bare_stop["was_running"])

        # 2) P0: 非 Windows 附着分支严禁向裸 PID 发送 os.kill(SIGKILL)
        posix_st = self.root / "r4_posix_state.json"
        posix_st.write_text("{}", encoding="utf-8")
        with mock.patch.object(video_runner.os, "name", "posix"), \
             mock.patch.object(video_runner, "_verify_daemon_process_identity", return_value=True), \
             mock.patch.object(video_runner, "_is_pid_alive", return_value=True), \
             mock.patch.object(video_runner.os, "kill") as mock_kill:
            id_ok, stopped_ok, reason_str = video_runner._verify_and_terminate_daemon_pid(
                98765, {"pid": 98765}, posix_st, timeout_sec=0.2,
            )
            mock_kill.assert_not_called()
        self.assertTrue(id_ok)
        self.assertFalse(stopped_ok)
        self.assertIn("拒绝向裸 PID", reason_str)

        # 3) P0: flow_video_worker._serve_tcp_daemon 必须在浏览器上下文 __aexit__ 完全退出后再删除 state 文件
        events_order: list[str] = []
        order_state = self.root / "r4_order_daemon.json"

        @_ctx.asynccontextmanager
        async def _fake_open_runtime(w_args: Any, out_dir: Path):
            events_order.append("ctx_enter")
            try:
                yield {
                    "client": None, "recorder": None, "settings": None, "profile_name": "ord_prof",
                    "profile_dir": self.root, "engine": "playwright", "gflow_version": "mock", "rt": None,
                }
            finally:
                events_order.append(f"ctx_exit_state_exists={order_state.is_file()}")

        orig_cleanup = video_worker._cleanup_daemon_state

        def _tracked_cleanup(sp: Path, owner_pid: int) -> None:
            events_order.append("cleanup_state")
            orig_cleanup(sp, owner_pid)

        w_args = _ap.Namespace(
            profile="ord_prof", browser_engine="playwright", host="127.0.0.1", port=0,
            state_file=str(order_state), auth_token="ord-token-123456", launch_id="lid-ord",
            idle_timeout_sec=0.05, out_dir=str(self.root), page_max_mints=9, page_max_age_sec=3300.0,
            ledger_path=str(self.ledger), mock_ipc=True,
        )
        with mock.patch.object(video_worker, "_open_daemon_runtime", _fake_open_runtime), \
             mock.patch.object(video_worker, "_cleanup_daemon_state", _tracked_cleanup), \
             mock.patch.object(video_worker, "_emit_safe", lambda *_: None):
            rc_srv = asyncio.run(video_worker._serve_tcp_daemon(w_args))
        self.assertEqual(rc_srv, 0)
        self.assertEqual(events_order, ["ctx_enter", "ctx_exit_state_exists=True", "cleanup_state"])
        self.assertFalse(order_state.exists())

        # 4) P1-1: localhost / [::1] 归一化为字面环回 IP 后再调用 socket.create_connection，且锁定 state 端点
        self.assertEqual(video_runner._normalize_loopback_host("localhost"), "127.0.0.1")
        self.assertEqual(video_runner._normalize_loopback_host("LOCALHOST"), "127.0.0.1")
        self.assertEqual(video_runner._normalize_loopback_host("[::1]"), "::1")
        self.assertIsNone(video_runner._normalize_loopback_host("0.0.0.0"))
        self.assertIsNone(video_runner._normalize_loopback_host("localhost.evil.test"))

        seen_addrs: list[tuple[str, int]] = []

        class _DummySock:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def settimeout(self, t):
                pass
            def sendall(self, b):
                pass
            def makefile(self, *a, **kw):
                import io as _io
                return _io.StringIO(json.dumps({
                    "ok": True, "event": "pong", "healthy": True, "host": "localhost", "port": 19991,
                    "profile": "p1", "requested_profile": "p1", "engine": "playwright", "mock_ipc": True,
                    "gflow_version": "mock", "visibility": "headed", "transport": "ui_automation",
                    "chrome_channel": "chrome", "idle_timeout_sec": 1500, "page_max_mints": 9, "page_max_age_sec": 3300,
                }) + "\n")

        def _fake_create_conn(addr, timeout=None):
            seen_addrs.append((addr[0], int(addr[1])))
            return _DummySock()

        lh_state = self.root / "r4_localhost_state.json"
        lh_state.write_text(json.dumps({
            "pid": os.getpid(), "host": "localhost", "port": 19991, "token": "tok-lh",
        }), encoding="utf-8")
        with mock.patch.object(video_runner.socket, "create_connection", side_effect=_fake_create_conn):
            pr = video_runner.probe_video_daemon(
                lh_state, profile="p1", engine="playwright", mock_ipc=True, governor=guard.TrafficGovernor(self.ledger),
            )
        self.assertIsNotNone(pr)
        self.assertEqual(pr["host"], "127.0.0.1")
        self.assertEqual(pr["port"], 19991)
        self.assertTrue(all(h == "127.0.0.1" and p == 19991 for h, p in seen_addrs))

    def test_v21_r4_p1_2_p1_3_p1_4_p1_5_sources_entity_guard_profile_and_input_mids(self) -> None:
        from unittest import mock
        import flow_runner as video_runner

        proj_a = "aaaaaaaa-1111-4111-8111-111111111111"
        proj_c = "cccccccc-3333-4333-8333-333333333333"
        uid_map = "12121212-3434-4545-8686-787878787878"
        uid_db = "23232323-4545-4646-8787-898989898989"
        uid_mention = "34343434-5656-4747-8888-909090909090"

        char_dir = self.root / "characters"
        scene_dir = self.root / "scenes"
        portrait_leo = _make_pattern_png(char_dir / "Leo_portrait.png", "a")
        scene_prop = _make_pattern_png(scene_dir / "office_desk.png", "b")
        db_asset_img = _make_pattern_png(self.root / "db_asset.png", "c")
        mention_img = _make_pattern_png(self.root / "hero_media.png", "d")

        reg_file = self.root / "char_reg_r4.json"
        reg_file.write_text(json.dumps({
            "project_characters": {
                proj_a: {"Leo": {"entity_id": "ent-leo-a", "neutral_name": "Leo", "portrait_path": str(portrait_leo)}},
            },
        }, ensure_ascii=False), encoding="utf-8")

        media_map_file = self.root / "media_map_r4.json"
        media_map_file.write_text(json.dumps({
            "project_id": proj_a,
            "profile": "prof_alpha",
            "jobs": {
                "done_scene": {
                    "status": "DONE", "project_id": proj_a, "profile": "prof_alpha",
                    "out_file": str(scene_prop), "media_id": uid_map, "sha256": adapters.sha256_file(scene_prop),
                },
            },
        }, ensure_ascii=False), encoding="utf-8")

        db_r4 = self.root / "r4_gflow.db"
        self._create_mock_gflow_db(db_r4, [
            ("prof_alpha", proj_a, uid_db, "image", "ready", json.dumps({"display_name": "DBAsset"}), str(db_asset_img), None),
            ("prof_alpha", proj_a, uid_mention, "image", "ready", json.dumps({"display_name": "HeroMedia"}), str(mention_img), None),
        ])

        # 1) P1-2: plan 持久化 sources，普通 run 不重传参数自动生效，且显式传参可覆盖、缺损文件报错
        jobs_src = self.root / "jobs_src_r4.json"
        jobs_src.write_text(json.dumps({
            "project_id": proj_a,
            "jobs": [{
                "job_id": "j_src", "prompt": "Leo at desk", "model": "nano2", "count": 1,
                "refs": [str(portrait_leo), str(scene_prop), str(db_asset_img)],
                "reference_entities": ["ent-leo-a"],
            }],
        }, ensure_ascii=False), encoding="utf-8")
        work_src = self.root / "work_src_r4"
        with mock.patch.dict(os.environ, {"GFLOW_CLI_PROFILE": "prof_alpha"}):
            rc_p, _, err_p = _run_cli([
                "plan", "--work-dir", str(work_src), "--jobs-file", str(jobs_src),
                "--character-registry", str(reg_file), "--reuse-project-media-map", str(media_map_file),
                "--gflow-db", str(db_r4), "--ledger-path", str(self.ledger),
            ])
            self.assertEqual(rc_p, 0, err_p)
            saved_plan = json.loads((work_src / "flow_image_plan.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_plan["sources"]["character_registry"], str(reg_file.resolve()))
            self.assertEqual(saved_plan["sources"]["reuse_project_media_map"], str(media_map_file.resolve()))
            self.assertEqual(saved_plan["sources"]["gflow_db"], str(db_r4.resolve()))
            self.assertFalse(saved_plan["sources"]["no_gflow_db_reuse"])

            # 普通 run 省略全部来源参数：仍自动继承注册表去重 + media_map 复用 + gflow_db 复用 => est_uploads == 0
            rc_r, out_r, err_r = _run_cli([
                "run", "--work-dir", str(work_src), "--dry-run", "--ledger-path", str(self.ledger),
            ])
            self.assertEqual(rc_r, 0, err_r)
            dry_job = json.loads(out_r)["jobs"][0]
            self.assertEqual(dry_job["est_uploads"], 0)
            self.assertIn(uid_map, dry_job["gflow_args"])
            self.assertIn(uid_db, dry_job["gflow_args"])

            # plan 设 --no-gflow-db-reuse，run 省略参数时继承禁用；run 显式传 --gflow-db 可覆盖开启
            work_ndb = self.root / "work_ndb_r4"
            rc_p2, _, _ = _run_cli([
                "plan", "--work-dir", str(work_ndb), "--jobs-file", str(jobs_src),
                "--character-registry", str(reg_file), "--reuse-project-media-map", str(media_map_file),
                "--no-gflow-db-reuse", "--ledger-path", str(self.ledger),
            ])
            self.assertEqual(rc_p2, 0)
            rc_r_inh, out_inh, _ = _run_cli(["run", "--work-dir", str(work_ndb), "--dry-run", "--ledger-path", str(self.ledger)])
            self.assertEqual(rc_r_inh, 0)
            self.assertEqual(json.loads(out_inh)["jobs"][0]["est_uploads"], 1)  # db_asset_img 未走 DB 复用
            rc_r_ovr, out_ovr, _ = _run_cli([
                "run", "--work-dir", str(work_ndb), "--dry-run", "--gflow-db", str(db_r4), "--ledger-path", str(self.ledger),
            ])
            self.assertEqual(rc_r_ovr, 0)
            self.assertEqual(json.loads(out_ovr)["jobs"][0]["est_uploads"], 0)  # 显式 --gflow-db 成功覆盖

            # 持久化引用的显式文件缺失时必须返回 EXIT_VALIDATION_ERROR，绝不静默丢弃
            missing_copy = self.root / "temp_map_to_delete.json"
            missing_copy.write_text(media_map_file.read_text(encoding="utf-8"), encoding="utf-8")
            work_del = self.root / "work_del_r4"
            _run_cli([
                "plan", "--work-dir", str(work_del), "--jobs-file", str(jobs_src),
                "--reuse-project-media-map", str(missing_copy), "--gflow-db", "none", "--ledger-path", str(self.ledger),
            ])
            missing_copy.unlink()
            rc_del, _, err_del = _run_cli(["run", "--work-dir", str(work_del), "--dry-run", "--ledger-path", str(self.ledger)])
            self.assertEqual(rc_del, guard.EXIT_VALIDATION_ERROR)
            self.assertIn("项目媒体映射缺失或格式错误", err_del)

        # 2) P1-3: 跨项目切换清空显式实体且无确认可用的本地肖像替代（纯实体或仅剩场景图）必须阻断
        jobs_ent_guard = self.root / "jobs_ent_guard_r4.json"
        jobs_ent_guard.write_text(json.dumps({
            "project_id": proj_a,
            "jobs": [
                {"job_id": "pure_entity", "prompt": "hero standing", "model": "nano2", "count": 1, "refs": [], "reference_entities": ["ent-leo-a"]},
                {"job_id": "entity_with_scene_only", "prompt": "hero in office", "model": "nano2", "count": 1, "refs": [str(scene_prop)], "reference_entities": ["ent-leo-a"]},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        work_eg = self.root / "work_eg_r4"
        _run_cli([
            "plan", "--work-dir", str(work_eg), "--jobs-file", str(jobs_ent_guard),
            "--character-registry", str(reg_file), "--gflow-db", "none", "--ledger-path", str(self.ledger),
        ])
        for jid_eg in ("pure_entity", "entity_with_scene_only"):
            rc_eg, _, err_eg = _run_cli([
                "run", "--work-dir", str(work_eg), "--dry-run", "--project-id", proj_c,
                "--jobs", jid_eg, "--ledger-path", str(self.ledger),
            ])
            self.assertEqual(rc_eg, guard.EXIT_VALIDATION_ERROR, jid_eg)
            self.assertIn("缺少确认可用的本地肖像替代引用", err_eg)

        # 3) P1-4 & P1-5: 默认 profile 切换后两次均省略 --profile 拒绝旧 daemon + 有效 profile 贯穿请求与归档 + worker input_media_ids 触发 Same Image
        stale_daemon_st = self.root / "stale_default_daemon.json"
        stale_daemon_st.write_text(json.dumps({
            "pid": os.getpid(), "host": "127.0.0.1", "port": 19992, "token": "tok-stale",
        }), encoding="utf-8")
        stale_pong = {
            "ok": True, "event": "pong", "healthy": True, "host": "127.0.0.1", "port": 19992,
            "requested_profile": "", "profile": "prof_alpha", "engine": "playwright", "mock_ipc": True,
            "gflow_version": "mock", "visibility": "headed", "transport": "ui_automation",
            "chrome_channel": "chrome", "idle_timeout_sec": 1500, "page_max_mints": 9, "page_max_age_sec": 3300,
        }
        with mock.patch.dict(os.environ, {"GFLOW_CLI_PROFILE": "prof_beta"}), \
             mock.patch.object(video_runner, "_daemon_rpc", return_value=stale_pong):
            pr_sw = video_runner.probe_video_daemon(
                stale_daemon_st, profile="", engine="auto", mock_ipc=True, governor=guard.TrafficGovernor(self.ledger),
            )
            self.assertIsNotNone(pr_sw)
            self.assertFalse(pr_sw["handshake_ok"])
            self.assertFalse(pr_sw["healthy"])
            rc_sw_blk, _, _ = _run_cli([
                "run", "--work-dir", str(work_src), "--session-mode", "daemon", "--worker-mock-ipc",
                "--daemon-state-file", str(stale_daemon_st), "--lock-path", str(self.lock),
                "--no-sleep", "--ledger-path", str(self.ledger),
            ])
            self.assertEqual(rc_sw_blk, guard.EXIT_HARD_BLOCK)

        # P1-4 贯穿载荷与归档 + P1-5 worker 返回 input_media_ids 触发 Same Image 拦截
        work_mention_si = self.root / "work_mention_si"
        jobs_mention_si = self.root / "jobs_mention_si.json"
        jobs_mention_si.write_text(json.dumps({
            "project_id": proj_a,
            "jobs": [
                {"job_id": "j_prof_ok", "prompt": "sunset", "model": "nano2", "count": 1, "refs": []},
                {"job_id": "j_sdk_mention_si", "prompt": "remix @HeroMedia", "model": "nano2", "count": 1, "refs": []},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        led_m = self.root / "led_mention_si.json"
        with mock.patch.dict(os.environ, {"GFLOW_CLI_PROFILE": "prof_alpha"}):
            rc_mp, _, err_mp = _run_cli([
                "plan", "--work-dir", str(work_mention_si), "--jobs-file", str(jobs_mention_si),
                "--gflow-db", str(db_r4), "--ledger-path", str(led_m),
            ])
            self.assertEqual(rc_mp, 0, err_mp)

            out_ok_img = _make_pattern_png(work_mention_si / "out" / "j_prof_ok.png", "b")
            out_dup_img = work_mention_si / "out" / "j_sdk_mention_si.png"
            out_dup_img.parent.mkdir(parents=True, exist_ok=True)
            out_dup_img.write_bytes(mention_img.read_bytes())  # 与 @HeroMedia 对应的 mention_img 完全一致

            captured_payloads: list[dict[str, Any]] = []
            fake_w = mock.MagicMock(pid=91911, jobs_run=0, already_running=False, chrome_launch_id="lid-r4")

            def _gen_side_effect(payload: dict[str, Any], timeout: int = 420) -> dict[str, Any]:
                captured_payloads.append(dict(payload))
                if payload["job_id"] == "j_prof_ok":
                    return {
                        "ok": True, "exit_code": 0, "profile": "prof_alpha", "project_id": proj_a,
                        "images": [str(out_ok_img)], "media_ids": ["77777777-1111-4111-8111-111111111111"],
                        "input_media_ids": [], "upload_tokens": 0, "uploads_sent": False, "upload_uncertain": False,
                    }
                return {
                    "ok": True, "exit_code": 0, "profile": "prof_alpha", "project_id": proj_a,
                    "images": [str(out_dup_img)], "media_ids": ["88888888-2222-4222-8222-222222222222"],
                    "input_media_ids": [uid_mention],  # SDK mentions.py:501 从 @HeroMedia 解析注入
                    "upload_tokens": 0, "uploads_sent": False, "upload_uncertain": False,
                }

            fake_w.generate.side_effect = _gen_side_effect
            with mock.patch.object(runner, "_start_image_session", return_value=fake_w):
                rc_ok_p, _, err_ok_p = _run_cli([
                    "run", "--work-dir", str(work_mention_si), "--session-mode", "warm", "--lock-path", str(self.lock),
                    "--no-sleep", "--jobs", "j_prof_ok", "--ledger-path", str(led_m),
                ])
                self.assertEqual(rc_ok_p, 0, err_ok_p)
                rc_si_m, _, _ = _run_cli([
                    "run", "--work-dir", str(work_mention_si), "--session-mode", "warm", "--lock-path", str(self.lock),
                    "--no-sleep", "--jobs", "j_sdk_mention_si", "--ledger-path", str(led_m),
                ])
                self.assertEqual(rc_si_m, guard.EXIT_SAME_IMAGE)

            self.assertEqual([p["profile"] for p in captured_payloads], ["prof_alpha", "prof_alpha"])
            st_m = json.loads((work_mention_si / "flow_image_state.json").read_text(encoding="utf-8"))
            self.assertEqual(st_m["jobs"]["j_prof_ok"]["profile"], "prof_alpha")
            self.assertEqual(st_m["jobs"]["j_sdk_mention_si"]["status"], "SAME_IMAGE_SUSPECT")
            self.assertEqual(st_m["jobs"]["j_sdk_mention_si"]["effective_input_media_ids"], [uid_mention])

    def test_v21_r4_p1_6_p1_7_real_sdk_upload_receipts_and_equals_video_args(self) -> None:
        import asyncio
        import dataclasses
        import subprocess
        from unittest import mock
        import flow_runner as video_runner
        import flow_session_worker as session_worker
        import flow_video_worker as video_worker

        # 1) P1-6 图片侧：composer 残余 ref_paths 未观测时不假报 uploads_sent=True；观测到真实上传/去重事件时精确记账
        local_ref_c = _make_pattern_png(self.root / "composer_ref.png", "a")
        out_c = self.root / "composer_out.png"
        mention_injected_uid = "abababab-1212-4343-8585-cdcdcdcdcdcd"

        @dataclasses.dataclass
        class _CImageRef:
            name: str
            local_path: str = ""

        @dataclasses.dataclass
        class _CProj:
            project_id: str
            title: str = ""

        @dataclasses.dataclass
        class _CReq:
            prompt: str
            aspect: str
            model: str
            refs: tuple[Any, ...] = ()
            ref_paths: tuple[Path, ...] = ()
            reference_entities: tuple[str, ...] = ()
            reference_entity_names: tuple[str, ...] = ()
            count: int = 1
            ui_mode: Any = None

        @dataclasses.dataclass
        class _CImg:
            media_name: str

        class _CFakeStructlog:
            def __init__(self) -> None:
                self._procs: list[Any] = []
                self._wrapper: Any = None
            def get_config(self) -> dict[str, Any]:
                return {"processors": list(self._procs), "wrapper_class": self._wrapper}
            def configure(self, **kw: Any) -> None:
                if "processors" in kw:
                    self._procs = list(kw["processors"])
                if "wrapper_class" in kw:
                    self._wrapper = kw["wrapper_class"]
            def emit(self, event: str, **fields: Any) -> None:
                ed = {"event": event, **fields}
                for p in list(self._procs):
                    ed = p(None, "info", ed)

        fake_slog = _CFakeStructlog()

        class _ComposerClient:
            def __init__(self, mode_emit: str = "none") -> None:
                self.mode_emit = mode_emit
            async def upload_reference_in_place(self, project_id: str, path: Path) -> None:
                return None  # labs 路径返回 None，保留在 final_req.ref_paths 交由 composer 处理
            async def generate_image(self, *, project_id: str, req: _CReq, **kw: Any) -> _CImg:
                if self.mode_emit == "uploaded":
                    fake_slog.emit("ui_automation_video.image_uploaded", target="ref0", status=200)
                elif self.mode_emit == "deduped":
                    fake_slog.emit("ui_automation_video.reference_deduped_by_filename", filename="composer_ref.png")
                elif self.mode_emit == "uuid_selected_existing":
                    fake_slog.emit("ui_automation_video.image_ref_selected_existing", media_id="11111111-2222-4333-8444-555555555555")
                elif self.mode_emit == "uuid_fb_abort":
                    fake_slog.emit("ui_automation_video.image_ref_upload_fallback", media_id="11111111-2222-4333-8444-555555555555")
                    raise RuntimeError("browser lost mid fallback upload")
                elif self.mode_emit == "uuid_fb_plus_unobs_local":
                    fake_slog.emit("ui_automation_video.image_ref_upload_fallback", media_id="11111111-2222-4333-8444-555555555555")
                    fake_slog.emit("ui_automation_video.image_uploaded", target="image_ref", status=200)
                return _CImg("dededede-1111-4222-8333-444444444444")
            async def download_image(self, img: _CImg, target: Path) -> Path:
                _make_pattern_png(target, "b")
                return target

        async def _reusing_keep_composer(tracked_client: Any, req: _CReq, *, generate: Any, **kw: Any):
            for p in req.ref_paths:
                await tracked_client.upload_reference_in_place(kw["project"].project_id, p)
            # 保持 ref_paths 非空进入 composer
            return await generate(req), req

        async def _resolve_inject_mention(c: Any, req: _CReq, **kw: Any) -> _CReq:
            return dataclasses.replace(req, refs=tuple([*req.refs, _CImageRef(mention_injected_uid)]))

        rt_c = {
            "structlog": fake_slog,
            "ConfigurationError": ValueError,
            "Model": mock.MagicMock(from_cli=lambda v: v),
            "Aspect": mock.MagicMock(from_cli=lambda v: v),
            "UiMode": lambda v: v,
            "ImageRef": _CImageRef,
            "ProjectInfo": _CProj,
            "GenerateImageRequest": _CReq,
            "_classify_ref": lambda s: _CImageRef(s) if guard.is_media_uuid(s) else Path(s),
            "_enrich_uuid_refs": lambda refs, prof, project_id="": list(refs),
            "resolve_and_apply": _resolve_inject_mention,
            "wire_refresh_resolver": lambda c, **kw: None,
            "generate_reusing_uploads": _reusing_keep_composer,
            "_record_generated_images_safe": lambda *a, **kw: None,
            "record_failed_operation_safe": lambda *a, **kw: None,
            "record_undownloaded_images_safe": lambda *a, **kw: [],
            "numbered_path": lambda p, i: p.with_name(f"{p.stem}_{i}{p.suffix}"),
            "OperationKind": mock.MagicMock(),
            "BrowserSessionClosedError": RuntimeError,
            "RelaunchFailed": RuntimeError,
            "logger": mock.MagicMock(),
        }
        cmd_c = {
            "job_id": "jc1", "mode": "i2i", "prompt": "hero @Media", "model": "nano2", "aspect": "16:9",
            "count": 1, "refs": [str(local_ref_c)], "project_id": "proj-c", "output_file": str(out_c),
            "profile": "default",
        }
        # 1a) 未观测到 composer 实测回执：严禁标 uploads_sent=True，必须标 upload_uncertain=True, upload_tokens=1
        res_unobs, _ = asyncio.run(session_worker._handle_generate(
            cmd_c, client=_ComposerClient("none"), recorder=mock.MagicMock(),
            profile_name="default", profile_dir=self.root, default_out_dir=self.root, rt=rt_c,
        ))
        self.assertTrue(res_unobs["ok"])
        self.assertEqual(res_unobs["upload_tokens"], 1)
        self.assertFalse(res_unobs["uploads_sent"])
        self.assertTrue(res_unobs["upload_uncertain"])
        self.assertIn(mention_injected_uid, res_unobs["input_media_ids"])

        # 1b) 观测到真实 image_uploaded：uploads_sent=True, upload_uncertain=False, upload_tokens=1
        res_obs_up, _ = asyncio.run(session_worker._handle_generate(
            cmd_c, client=_ComposerClient("uploaded"), recorder=mock.MagicMock(),
            profile_name="default", profile_dir=self.root, default_out_dir=self.root, rt=rt_c,
        ))
        self.assertEqual(res_obs_up["upload_tokens"], 1)
        self.assertTrue(res_obs_up["uploads_sent"])
        self.assertFalse(res_obs_up["upload_uncertain"])

        # 1c) 观测到同文件名库内去重 reference_deduped_by_filename：upload_tokens=0, uploads_sent=False, upload_uncertain=False
        res_obs_dd, _ = asyncio.run(session_worker._handle_generate(
            cmd_c, client=_ComposerClient("deduped"), recorder=mock.MagicMock(),
            profile_name="default", profile_dir=self.root, default_out_dir=self.root, rt=rt_c,
        ))
        self.assertEqual(res_obs_dd["upload_tokens"], 0)
        self.assertFalse(res_obs_dd["uploads_sent"])
        self.assertFalse(res_obs_dd["upload_uncertain"])

        # 1d) UUID ImageRef(local_path=...) 站内复用 vs 回退上传中途中断 vs 无事件回执 vs 与未观测本地 ref_paths 并发不误抵消
        uuid_with_local = "11111111-2222-4333-8444-555555555555"
        rt_uuid_fb = {
            **rt_c,
            "_enrich_uuid_refs": lambda refs, prof, project_id="": [
                _CImageRef(r.name, local_path=str(local_ref_c)) if r.name == uuid_with_local else r for r in refs
            ],
            "GFlowError": type("_UnusedGFlowError", (Exception,), {}),
            "click": mock.MagicMock(ClickException=type("_UnusedClickError", (Exception,), {})),
            "exit_code_for": lambda exc: 1,
            "legacy_exit_code_for": lambda exc: 1,
            "pre_submit_error_types": (),
        }
        cmd_uuid_only = {**cmd_c, "refs": [uuid_with_local]}

        res_u_sel, _ = asyncio.run(session_worker._handle_generate(
            cmd_uuid_only, client=_ComposerClient("uuid_selected_existing"), recorder=mock.MagicMock(),
            profile_name="default", profile_dir=self.root, default_out_dir=self.root, rt=rt_uuid_fb,
        ))
        self.assertEqual((res_u_sel["upload_tokens"], res_u_sel["uploads_sent"], res_u_sel["upload_uncertain"]), (0, False, False))

        res_u_abort, _ = asyncio.run(session_worker._handle_generate(
            cmd_uuid_only, client=_ComposerClient("uuid_fb_abort"), recorder=mock.MagicMock(),
            profile_name="default", profile_dir=self.root, default_out_dir=self.root, rt=rt_uuid_fb,
        ))
        self.assertFalse(res_u_abort["ok"])
        self.assertEqual((res_u_abort["upload_tokens"], res_u_abort["uploads_sent"], res_u_abort["upload_uncertain"]), (1, False, True))

        res_u_unobs, _ = asyncio.run(session_worker._handle_generate(
            cmd_uuid_only, client=_ComposerClient("none"), recorder=mock.MagicMock(),
            profile_name="default", profile_dir=self.root, default_out_dir=self.root, rt=rt_uuid_fb,
        ))
        self.assertEqual((res_u_unobs["upload_tokens"], res_u_unobs["uploads_sent"], res_u_unobs["upload_uncertain"]), (1, False, True))

        cmd_both = {**cmd_c, "refs": [uuid_with_local, str(local_ref_c)]}
        res_u_both, _ = asyncio.run(session_worker._handle_generate(
            cmd_both, client=_ComposerClient("uuid_fb_plus_unobs_local"), recorder=mock.MagicMock(),
            profile_name="default", profile_dir=self.root, default_out_dir=self.root, rt=rt_uuid_fb,
        ))
        self.assertEqual((res_u_both["upload_tokens"], res_u_both["uploads_sent"], res_u_both["upload_uncertain"]), (2, True, True))

        # 2) P1-6 视频侧：UUID 首尾帧本地回退候选在真 gflow_cli _video_frames 路径下的观测与待对账断言
        gflow_py = (Path.home() / r"AppData\Roaming\uv\tools\gflow-cli\Scripts\python.exe")
        frame_uid = "90909090-1234-4567-89ab-cdef01234567"
        frame_file = _make_pattern_png(self.root / "frame_fallback.png", "c")
        frame_sha = adapters.sha256_file(frame_file)
        if gflow_py.is_file():
            # 直接在 gflow venv 中驱动真实 FrameAttachMixin._attach_frame_by_media_id（Mock Page，零 Chrome / 零网络）
            probe_code = (
                "import asyncio, json, sys, structlog\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})\n"
                "from flow_traffic_guard import observe_sdk_upload_events\n"
                "from flow_video_worker import _summarize_video_upload_receipt\n"
                "from gflow_cli.api.transports import ui_automation_video as uav\n"
                "class _Loc:\n"
                "    async def click(self, *a, **k): pass\n"
                "class _Page:\n"
                "    async def wait_for_timeout(self, ms): pass\n"
                "async def run_case(select_ok: bool):\n"
                "    orig_res = uav.VideoGenerationMixin._resolve_frame_slot\n"
                "    orig_sync = uav.VideoGenerationMixin._sync_picker_project\n"
                "    orig_sel = uav.VideoGenerationMixin._select_existing_asset\n"
                "    orig_up = uav.VideoGenerationMixin._upload_via_open_dialog\n"
                "    async def _fake_up(page, local_path, *, log_label, out_dir=None, timeout_s=120.0):\n"
                "        structlog.get_logger('test').info('ui_automation_video.image_uploaded', target=log_label, status=200)\n"
                "    uav.VideoGenerationMixin._resolve_frame_slot = staticmethod(lambda *a, **k: asyncio.sleep(0, result=_Loc()))\n"
                "    uav.VideoGenerationMixin._sync_picker_project = staticmethod(lambda *a, **k: asyncio.sleep(0))\n"
                "    uav.VideoGenerationMixin._select_existing_asset = staticmethod(lambda *a, **k: asyncio.sleep(0, result=select_ok))\n"
                "    uav.VideoGenerationMixin._upload_via_open_dialog = staticmethod(_fake_up)\n"
                "    try:\n"
                "        with observe_sdk_upload_events(structlog) as tr:\n"
                f"            await uav.VideoGenerationMixin._attach_frame_by_media_id(_Page(), 0, 'Start', {frame_uid!r}, 'Cap', out_dir=None, local_path=Path({str(frame_file)!r}), local_sha256={frame_sha!r})\n"
                "        return _summarize_video_upload_receipt(0, 1, True, tr)\n"
                "    finally:\n"
                "        uav.VideoGenerationMixin._resolve_frame_slot = orig_res\n"
                "        uav.VideoGenerationMixin._sync_picker_project = orig_sync\n"
                "        uav.VideoGenerationMixin._select_existing_asset = orig_sel\n"
                "        uav.VideoGenerationMixin._upload_via_open_dialog = orig_up\n"
                "print(json.dumps({'in_place': asyncio.run(run_case(True)), 'fallback': asyncio.run(run_case(False))}))\n"
            )
            proc_sdk = subprocess.run([str(gflow_py), "-B", "-c", probe_code], capture_output=True, text=True, timeout=20, check=False)
            self.assertEqual(proc_sdk.returncode, 0, proc_sdk.stderr)
            sdk_res = json.loads(proc_sdk.stdout.strip().splitlines()[-1])
            self.assertEqual(sdk_res["in_place"]["upload_tokens"], 0)
            self.assertFalse(sdk_res["in_place"]["uploads_sent"])
            self.assertFalse(sdk_res["in_place"]["upload_uncertain"])
            self.assertEqual(sdk_res["fallback"]["upload_tokens"], 1)
            self.assertTrue(sdk_res["fallback"]["uploads_sent"])
            self.assertFalse(sdk_res["fallback"]["upload_uncertain"])
            self.assertEqual(sdk_res["fallback"]["fallback_uploads_triggered"], 1)

        # 无观测回执的 UUID 本地回退候选 -> 必须保留 upload_uncertain=True, uploads_sent=False, upload_tokens=1 供上传独立观测，但 10m 生成令牌窗仅计 submit_tokens=1；纯零上传无候选 -> 0/False/False
        rec_unobs_fb = video_worker._summarize_video_upload_receipt(0, 1, True, guard.UploadEventTracker())
        self.assertEqual(rec_unobs_fb["upload_tokens"], 1)
        self.assertFalse(rec_unobs_fb["uploads_sent"])
        self.assertTrue(rec_unobs_fb["upload_uncertain"])
        rec_zero = video_worker._summarize_video_upload_receipt(0, 0, True, guard.UploadEventTracker())
        self.assertEqual((rec_zero["upload_tokens"], rec_zero["uploads_sent"], rec_zero["upload_uncertain"]), (0, False, False))

        gov_unc = guard.TrafficGovernor(self.root / "led_unc_waf.json")
        gov_unc.record_event(
            "i2v", "ep01", "S01", 20.0, "OK", 0, model="veo31-fast", recaptcha_tokens=1, submit_tokens=1,
            upload_tokens=rec_unobs_fb["upload_tokens"], uploads_sent=rec_unobs_fb["uploads_sent"],
            upload_uncertain=rec_unobs_fb["upload_uncertain"], request_sent=True,
        )
        sum_unc = gov_unc.summarize(guard.TrafficPolicy())
        self.assertEqual(sum_unc["waf_window_submit_tokens"], 1)
        self.assertEqual(sum_unc["waf_window_upload_tokens"], 1)
        self.assertEqual(sum_unc["waf_window_tokens"], 1)

        # 3) P1-7: 视频等号形式参数在预检、中性名路径暂存、输入哈希提取、360p 拦截与 IPC 载荷间 100% 一致
        zh_dir = self.root / "中文素材目录"
        start_eq = _make_pattern_png(zh_dir / "首帧_角色A.png", "a")
        end_eq = _make_pattern_png(zh_dir / "尾帧_角色B.png", "b")
        ref_eq = _make_pattern_png(zh_dir / "参考图_场景C.png", "c")
        eq_args = [
            "video", "i2v", "cinematic walk",
            f"--initial-frame={start_eq}",
            f"--end-frame={end_eq}",
            f"--ref={ref_eq}",
            "--aspect=9:16",
            "--model=veo31-fast",
            "--duration=8",
            "--count=2",
            "--max-credits=40",
            f"--out-file={self.root / 'eq_out.mp4'}",
            "--project=proj-eq-1",
            "--project-name=EqProj",
            "--resolution=720p",
            "--ui-mode=classic",
            "--profile=eq_prof",
        ]
        job_eq = {"segment_id": "S_EQ", "gflow_args": eq_args}
        est_eq, bad_eq = video_runner._inspect_video_job_media_inputs(job_eq)
        self.assertEqual(est_eq, 3)
        self.assertEqual(bad_eq, [])
        self.assertEqual(len(video_runner._extract_job_input_image_hashes(job_eq)), 3)
        self.assertTrue(video_runner._has_360p_resolution(["video", "t2v", "x", "--resolution=360p"]))

        cache_eq = self.root / "neutral_cache_eq"
        up_recs_eq: list[dict[str, Any]] = []
        with video_runner._stage_neutral_ref_args(eq_args, cache_dir=cache_eq, upload_records=up_recs_eq) as staged_eq:
            self.assertEqual(len(up_recs_eq), 3)
            ipc_eq = video_runner._gflow_args_to_video_worker_payload("S_EQ", staged_eq, self.root / "raw")
            self.assertIsNotNone(ipc_eq["start_image"])
            self.assertIsNotNone(ipc_eq["end_image"])
            self.assertEqual(len(ipc_eq["reference_images"]), 1)
            self.assertTrue(Path(ipc_eq["start_image"]).is_file())
            self.assertTrue(Path(ipc_eq["end_image"]).is_file())
            self.assertTrue(Path(ipc_eq["reference_images"][0]).is_file())
            self.assertTrue(ipc_eq["start_image"].isascii())
            self.assertEqual(ipc_eq["upload_tokens"], 3)
            self.assertEqual(ipc_eq["aspect"], "9:16")
            self.assertEqual(ipc_eq["model"], "veo31-fast")
            self.assertEqual(ipc_eq["duration"], 8)
            self.assertEqual(ipc_eq["count"], 2)
            self.assertEqual(ipc_eq["max_credits"], 40)
            self.assertEqual(ipc_eq["project_id"], "proj-eq-1")
            self.assertEqual(ipc_eq["project_name"], "EqProj")
            self.assertEqual(ipc_eq["resolution"], "720p")
            self.assertEqual(ipc_eq["ui_mode"], "classic")
            self.assertEqual(ipc_eq["profile"], "eq_prof")

        # --ref=<uuid> 在预检与 IPC 转换中均被一致拒绝
        bad_ref_args = ["video", "r2v", "walk", f"--ref={frame_uid}"]
        _, bad_uuids_eq = video_runner._inspect_video_job_media_inputs({"gflow_args": bad_ref_args})
        self.assertEqual(bad_uuids_eq, [frame_uid])
        with self.assertRaises(ValueError):
            video_runner._gflow_args_to_video_worker_payload("S_BAD", bad_ref_args, self.root)

    def test_v21_r5_all_remaining_audit_closures(self) -> None:
        import argparse
        import asyncio
        import dataclasses
        import time
        from unittest import mock
        import flow_runner as video_runner
        import flow_session_worker as session_worker
        import flow_video_worker as video_worker

        # ① 新 P0：默认 profile（非 "default"）下 daemon 管理命令/探活/启动/大休共享同一 state 路径，且跨波释放客户端后保留实例标识
        led_p0 = self.root / "r5_p0_ledger.json"
        gov_p0 = guard.TrafficGovernor(led_p0)
        with mock.patch.dict(os.environ, {"GFLOW_CLI_PROFILE": "prof_alpha"}):
            expected_state = video_runner._resolve_daemon_state_path("", "", governor=gov_p0)
            self.assertTrue(expected_state.name.endswith("_daemon_prof_alpha.json"), expected_state.name)
            self.assertEqual(
                expected_state,
                video_runner._resolve_daemon_state_path("prof_alpha", "", governor=gov_p0),
            )
            def_home_state = video_runner._resolve_daemon_state_path("", "", governor=None)
            self.assertEqual(def_home_state.name, "gflow_video_daemon_prof_alpha.json")

            # 验证 cmd_daemon_status / cmd_daemon_stop 在省略 --profile 时均定位到同一 expected_state
            ns_daemon = argparse.Namespace(
                profile="", daemon_state_file="", ledger_path=str(led_p0), timeout=1.0,
                max_per_hour=12, max_per_day=60, min_gap_sec=35.0, max_session_credits=120.0,
                max_daily_credits=600.0, min_remaining_credits=100.0, breaker_cooldown_sec=2100.0,
                block_peak=False, max_recaptcha_10m=8, char_cooldown_sec=900.0,
                cross_modal_cooldown_sec=900.0, max_chrome_launches_15m=2, max_chrome_launches_day=8,
            )
            buf_st = io.StringIO()
            with contextlib.redirect_stdout(buf_st):
                rc_ds = video_runner.cmd_daemon_status(ns_daemon)
            self.assertEqual(rc_ds, 0)
            st_out = json.loads(buf_st.getvalue())
            self.assertEqual(Path(st_out["state_file"]), expected_state)
            self.assertEqual(st_out["profile"], "prof_alpha")

            probe_calls: list[tuple[Path, str]] = []
            orig_probe = video_runner.probe_video_daemon

            def _spy_probe(sp: Path, *a: Any, **kw: Any) -> Any:
                probe_calls.append((Path(sp), str(kw.get("profile") or "")))
                return None

            ns_job = argparse.Namespace(
                profile="", daemon_state_file="", dry_run=False, browser_engine="auto", worker_mock_ipc=True,
            )
            with mock.patch.object(video_runner, "probe_video_daemon", side_effect=_spy_probe):
                video_runner._job_daemon_probe(ns_job, gov_p0, profile=None)
            self.assertEqual(probe_calls[-1], (expected_state, "prof_alpha"))

            # 跨波释放客户端后触发 heat_rest_due（active_worker is None）：必须携带已知实例标识调用 stop_video_daemon，缺 state 时阻断且不记大休
            work_cw = self.root / "r5_cross_wave_heat"
            jobs_cw = self.root / "r5_cw_jobs.json"
            jobs_cw.write_text(json.dumps({"jobs": [
                {"job_id": "cw_1", "prompt": "wave1", "model": "nano2", "count": 1},
                {"job_id": "cw_2", "prompt": "wave2", "model": "nano2", "count": 1},
            ]}, ensure_ascii=False), encoding="utf-8")
            rc_p_cw, _, err_p_cw = _run_cli([
                "plan", "--work-dir", str(work_cw), "--jobs-file", str(jobs_cw),
                "--batch-size", "1", "--ledger-path", str(led_p0), "--gflow-db", "none",
            ])
            self.assertEqual(rc_p_cw, 0, err_p_cw)

            stop_invocations: list[dict[str, Any]] = []
            orig_stop = video_runner.stop_video_daemon

            def _spy_stop_daemon(sp: Path, *a: Any, **kw: Any) -> dict[str, Any]:
                stop_invocations.append({"state_path": Path(sp), **kw})
                return orig_stop(sp, *a, **kw)

            class _FakeCrossWaveDaemonClient:
                is_daemon = True
                state_path = expected_state
                pid = 54321
                token = "tok-r5-alpha"
                chrome_launch_id = "lid-r5-alpha"
                already_running = False
                calls_sent = 0

                def generate(self, payload: dict[str, Any], timeout: int = 420) -> dict[str, Any]:
                    self.calls_sent += 1
                    out_f = Path(payload["output_file"])
                    out_f.parent.mkdir(parents=True, exist_ok=True)
                    _make_pattern_png(out_f, "a")
                    return {
                        "ok": True, "exit_code": 0, "profile": "prof_alpha", "project_id": "proj-cw",
                        "images": [str(out_f)], "media_ids": ["11111111-aaaa-4111-8111-111111111111"],
                        "upload_tokens": 0, "uploads_sent": False, "upload_uncertain": False, "request_sent": True,
                    }

                def close(self, force_stop: bool = False) -> dict[str, Any]:
                    return {"ok": True, "stopped": bool(force_stop), "was_running": True}

            # 确保 expected_state 不存在：模拟波间 state 丢失或 daemon 未被安全确认停机
            expected_state.unlink(missing_ok=True)
            with mock.patch.object(runner, "_image_session_mode", return_value="daemon"), \
                 mock.patch.object(runner, "_start_image_session", side_effect=lambda *a, **kw: _FakeCrossWaveDaemonClient()), \
                 mock.patch.object(runner, "stop_video_daemon", side_effect=_spy_stop_daemon), \
                 mock.patch.object(runner.time, "sleep", return_value=None):
                rc_cw_run, _, err_cw_run = _run_cli([
                    "run", "--work-dir", str(work_cw), "--lock-path", str(self.lock),
                    "--max-waves", "2",
                    "--daily-heat-rest-every", "1", "--wave-rest-min", "0", "--wave-rest-max", "0",
                    "--s2s-gap-sec", "0", "--finish-floor-sec", "0", "--min-gap-sec", "0",
                    "--ledger-path", str(led_p0), "--gflow-db", "none",
                ])
            self.assertEqual(rc_cw_run, guard.EXIT_HARD_BLOCK, err_cw_run)
            self.assertEqual(len(stop_invocations), 1)
            self.assertEqual(stop_invocations[0]["state_path"], expected_state)
            self.assertEqual(stop_invocations[0]["expected_pid"], 54321)
            self.assertEqual(stop_invocations[0]["expected_token"], "tok-r5-alpha")
            self.assertEqual(stop_invocations[0]["expected_launch_id"], "lid-r5-alpha")
            self.assertEqual(float(gov_p0.load().get("last_heat_rest_ts") or 0.0), 0.0)

        # ② P1-2 + P1-4：explicit_profile 优先级继承 vs 默认账户动态跟随 + 图片/视频真实 worker 缺/错 profile 阻断
        work_exp = self.root / "r5_exp_prof"
        jobs_exp = self.root / "r5_exp_jobs.json"
        jobs_exp.write_text(json.dumps({"jobs": [
            {"job_id": "ep_1", "prompt": "explicit plan profile", "model": "nano2", "count": 1},
        ]}, ensure_ascii=False), encoding="utf-8")
        led_exp = self.root / "r5_exp_led.json"
        with mock.patch.dict(os.environ, {"GFLOW_CLI_PROFILE": "acct_env_plan"}):
            rc_ep, _, err_ep = _run_cli([
                "plan", "--work-dir", str(work_exp), "--jobs-file", str(jobs_exp),
                "--profile", "acct_explicit", "--gflow-db", "none", "--ledger-path", str(led_exp),
            ])
            self.assertEqual(rc_ep, 0, err_ep)
        plan_exp_obj = json.loads((work_exp / "flow_image_plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan_exp_obj["sources"]["explicit_profile"], "acct_explicit")

        seen_profiles_exp: list[str] = []
        fake_w_exp = mock.MagicMock(pid=60001, jobs_run=0, already_running=False, chrome_launch_id="lid-exp")

        def _gen_exp(payload: dict[str, Any], timeout: int = 420) -> dict[str, Any]:
            seen_profiles_exp.append(str(payload.get("profile") or ""))
            out_f = Path(payload["output_file"])
            out_f.parent.mkdir(parents=True, exist_ok=True)
            _make_pattern_png(out_f, "b")
            return {
                "ok": True, "exit_code": 0, "profile": "acct_explicit", "project_id": "proj-exp",
                "images": [str(out_f)], "media_ids": ["22222222-bbbb-4222-8222-222222222222"],
                "upload_tokens": 0, "uploads_sent": False, "upload_uncertain": False,
            }

        fake_w_exp.generate.side_effect = _gen_exp
        with mock.patch.dict(os.environ, {"GFLOW_CLI_PROFILE": "acct_env_run"}), \
             mock.patch.object(runner, "_start_image_session", return_value=fake_w_exp):
            rc_er, _, err_er = _run_cli([
                "run", "--work-dir", str(work_exp), "--session-mode", "warm", "--lock-path", str(self.lock),
                "--no-sleep", "--ledger-path", str(led_exp),
            ])
        self.assertEqual(rc_er, 0, err_er)
        self.assertEqual(seen_profiles_exp, ["acct_explicit"])

        # 2b) plan 与 run 均省略 --profile 时，默认账户切换后 run 跟随新默认账户；且图片 worker 回传空 profile="" 被拦入待对账
        work_dyn = self.root / "r5_dyn_prof"
        led_dyn = self.root / "r5_dyn_led.json"
        with mock.patch.dict(os.environ, {"GFLOW_CLI_PROFILE": "acct_default_1"}):
            rc_dp, _, err_dp = _run_cli([
                "plan", "--work-dir", str(work_dyn), "--jobs-file", str(jobs_exp),
                "--gflow-db", "none", "--ledger-path", str(led_dyn),
            ])
            self.assertEqual(rc_dp, 0, err_dp)
        plan_dyn_obj = json.loads((work_dyn / "flow_image_plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan_dyn_obj["sources"]["explicit_profile"], "")
        self.assertEqual(plan_dyn_obj["sources"]["profile"], "acct_default_1")

        seen_profiles_dyn: list[str] = []
        fake_w_empty_prof = mock.MagicMock(pid=60002, jobs_run=0, already_running=False, chrome_launch_id="lid-empty")

        def _gen_empty_prof(payload: dict[str, Any], timeout: int = 420) -> dict[str, Any]:
            seen_profiles_dyn.append(str(payload.get("profile") or ""))
            out_f = Path(payload["output_file"])
            out_f.parent.mkdir(parents=True, exist_ok=True)
            _make_pattern_png(out_f, "c")
            return {
                "ok": True, "exit_code": 0, "profile": "", "project_id": "proj-dyn",
                "images": [str(out_f)], "media_ids": ["33333333-cccc-4333-8333-333333333333"],
                "upload_tokens": 0, "uploads_sent": False, "upload_uncertain": False,
            }

        fake_w_empty_prof.generate.side_effect = _gen_empty_prof
        with mock.patch.dict(os.environ, {"GFLOW_CLI_PROFILE": "acct_default_2"}), \
             mock.patch.object(runner, "_start_image_session", return_value=fake_w_empty_prof):
            rc_dr, _, _ = _run_cli([
                "run", "--work-dir", str(work_dyn), "--session-mode", "warm", "--lock-path", str(self.lock),
                "--no-sleep", "--ledger-path", str(led_dyn),
            ])
        self.assertEqual(seen_profiles_dyn, ["acct_default_2"])
        self.assertEqual(rc_dr, guard.EXIT_UNCERTAIN_IN_FLIGHT)
        st_dyn = json.loads((work_dyn / "flow_image_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st_dyn["jobs"]["ep_1"]["status"], "IN_FLIGHT_UNCERTAIN")
        self.assertEqual(st_dyn["jobs"]["ep_1"]["next_action"], "reconcile")

        # 2c) 视频 cmd_run 对 worker 回执缺 profile="" 同样拦入 IN_FLIGHT_UNCERTAIN (EXIT_UNCERTAIN_IN_FLIGHT)
        v_proj_root = self.root / "r5_video_proj"
        v_paths = video_runner.resolve_episode_paths(v_proj_root, "ep99")
        Path(v_paths["plan_path"]).parent.mkdir(parents=True, exist_ok=True)
        v_out_mp4 = Path(v_paths["raw_video_dir"]) / "S01.mp4"
        Path(v_paths["plan_path"]).write_text(json.dumps({
            "ok": True,
            "episode": "ep99",
            "jobs": [{
                "actionable": True, "duration_sec": 8,
                "segment_id": "S01", "wave_id": 1, "subcmd": "t2v", "mode": "t2v",
                "model_alias": "veo31-fast", "est_credits": 10.0, "out_file": str(v_out_mp4),
                "project_id": "proj-v", "gflow_args": ["video", "t2v", "ocean wave", "--project", "proj-v", "--out-file", str(v_out_mp4)],
            }],
        }, ensure_ascii=False), encoding="utf-8")
        led_v_prof = self.root / "r5_v_prof_led.json"
        fake_vw = mock.MagicMock(profile="acct_video", already_running=False, calls_sent=0, chrome_launch_id="lid-vw")
        fake_vw.generate_video.return_value = {
            "ok": True, "exit_code": 0, "profile": "", "media_id": "44444444-dddd-4444-8444-444444444444",
            "workflow_id": "wf-1", "project_id": "proj-v", "local_path": str(v_out_mp4),
            "upload_tokens": 0, "uploads_sent": False, "upload_uncertain": False, "request_sent": True,
        }
        v_ns = video_runner.build_parser().parse_args([
            "run", "--project-root", str(v_proj_root), "--episode", "ep99",
            "--session-mode", "warm", "--profile", "acct_video", "--gflow-bin", "gflow",
            "--gflow-db", "none", "--ledger-path", str(led_v_prof),
            "--skip-credit-probe", "--allow-over-project-cap",
            "--min-gap-sec", "0", "--cooldown-min", "0", "--cooldown-max", "0",
            "--cross-modal-cooldown-sec", "0", "--char-cooldown-sec", "0",
        ])
        with mock.patch.object(video_runner, "_explicit_cold_block", return_value=False), \
             mock.patch.object(video_runner, "_uses_local_stub", return_value=False), \
             mock.patch.object(video_runner, "_job_daemon_probe", return_value=None), \
             mock.patch.object(video_runner, "_start_job_session", return_value=fake_vw):
            rc_v_empty = video_runner.cmd_run(v_ns)
        self.assertEqual(rc_v_empty, guard.EXIT_UNCERTAIN_IN_FLIGHT)
        v_state_obj = json.loads(Path(v_paths["state_path"]).read_text(encoding="utf-8"))
        self.assertEqual(v_state_obj["segments"]["S01"]["status"], "IN_FLIGHT_UNCERTAIN")

        # ③ P1-3：跨项目肖像替代在原路径文件字节被篡改（与登记 SHA-256 不一致，即便同路径且文件名含角色名）时必须报错阻断
        leo_dir = self.root / "r5_chars"
        leo_portrait = _make_pattern_png(leo_dir / "Leo_portrait.png", "a")
        leo_orig_sha = adapters.sha256_file(leo_portrait)
        leo_reg = self.root / "r5_leo_reg.json"
        # 不在注册表显式写 portrait_sha256，验证 deduped_character_refs 记录的 plan 期 sha256 同样作为登记哈希拦截篡改！
        leo_reg.write_text(json.dumps({
            "project_characters": {
                "proj-src-r5": {
                    "Leo": {
                        "entity_id": "ent-leo-r5",
                        "neutral_name": "Leo",
                        "portrait_path": str(leo_portrait),
                    }
                }
            }
        }, ensure_ascii=False), encoding="utf-8")
        work_leo = self.root / "r5_work_leo"
        jobs_leo = self.root / "r5_jobs_leo.json"
        jobs_leo.write_text(json.dumps({"jobs": [{
            "job_id": "leo_1", "prompt": "cinematic portrait", "model": "nano2", "count": 1,
            "refs": [str(leo_portrait)], "reference_entities": ["ent-leo-r5"], "reference_entity_names": ["Leo"],
        }]}, ensure_ascii=False), encoding="utf-8")
        led_leo = self.root / "r5_led_leo.json"
        rc_lp, _, err_lp = _run_cli([
            "plan", "--work-dir", str(work_leo), "--jobs-file", str(jobs_leo),
            "--project-id", "proj-src-r5", "--character-registry", str(leo_reg),
            "--gflow-db", "none", "--ledger-path", str(led_leo),
        ])
        self.assertEqual(rc_lp, 0, err_lp)
        plan_leo_obj = json.loads((work_leo / "flow_image_plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan_leo_obj["jobs"][0]["meta"]["deduped_character_refs"][0]["sha256"], leo_orig_sha)

        # 篡改原路径文件内容（保持原路径与 Leo_portrait.png 文件名不变），跨项目切换到 proj-other-r5 必须阻断！
        _make_pattern_png(leo_portrait, "d")
        self.assertNotEqual(adapters.sha256_file(leo_portrait), leo_orig_sha)
        rc_lr_tampered, _, _ = _run_cli([
            "run", "--work-dir", str(work_leo), "--project-id", "proj-other-r5",
            "--dry-run", "--ledger-path", str(led_leo),
        ])
        self.assertEqual(rc_lr_tampered, guard.EXIT_VALIDATION_ERROR)

        # 恢复原字节后，跨项目切换使用已登记 SHA-256 一致的本地肖像替代可通过校验
        _make_pattern_png(leo_portrait, "a")
        self.assertEqual(adapters.sha256_file(leo_portrait), leo_orig_sha)
        rc_lr_restored, _, err_lr_ok = _run_cli([
            "run", "--work-dir", str(work_leo), "--project-id", "proj-other-r5",
            "--dry-run", "--ledger-path", str(led_leo),
        ])
        self.assertEqual(rc_lr_restored, 0, err_lr_ok)

        # ④ P1-6 + P1-7：单次回退+upload_incomplete 严格记 1 个待对账令牌 + 提交前 UUID 回退候选纳入 10m 窗 + `--` 参数边界
        # 4a) 视频侧与图片侧同一次尝试发出 fallback + upload_incomplete 仅计 1 个待对账令牌（非 2 个）
        tr_one_inc = guard.UploadEventTracker()
        tr_one_inc.record("ui_automation_video.frame_ref_upload_fallback", {"slot": "Start"})
        tr_one_inc.record("ui_automation_video.upload_incomplete", {})
        rec_v_inc = video_worker._summarize_video_upload_receipt(0, 1, True, tr_one_inc)
        self.assertEqual(rec_v_inc["upload_tokens"], 1)
        self.assertFalse(rec_v_inc["uploads_sent"])
        self.assertTrue(rec_v_inc["upload_uncertain"])

        @dataclasses.dataclass(frozen=True)
        class _ImgRefInc:
            name: str
            local_path: str = ""

        @dataclasses.dataclass(frozen=True)
        class _ImgReqInc:
            prompt: str
            aspect: str
            model: str
            refs: tuple[Any, ...] = ()
            ref_paths: tuple[Path, ...] = ()
            reference_entities: tuple[str, ...] = ()
            reference_entity_names: tuple[str, ...] = ()
            count: int = 1
            ui_mode: Any = None

        class _FakeStructlogInc:
            def __init__(self) -> None:
                self._procs: list[Any] = []
                self._wrap: Any = None

            def get_config(self) -> dict[str, Any]:
                return {"processors": list(self._procs), "wrapper_class": self._wrap}

            def configure(self, **kw: Any) -> None:
                if "processors" in kw:
                    self._procs = list(kw["processors"])

            def emit(self, event: str, **kw: Any) -> None:
                ed: dict[str, Any] = {"event": event, **kw}
                for proc_fn in list(self._procs):
                    ed = proc_fn(None, "info", ed)

        fake_slog_inc = _FakeStructlogInc()
        fb_img_file = _make_pattern_png(self.root / "r5_fb_inc.png", "b")
        uid_inc = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"

        class _ClientIncFail:
            async def generate_image(self, *, project_id: str, req: Any, **kw: Any) -> Any:
                fake_slog_inc.emit("ui_automation_video.image_ref_upload_fallback", media_id=uid_inc)
                fake_slog_inc.emit("ui_automation_video.upload_incomplete")
                raise RuntimeError("upload XHR timed out after fallback")

        rt_inc: dict[str, Any] = {
            "structlog": fake_slog_inc,
            "GFlowError": type("GFlowError", (Exception,), {"resolved_next_action": lambda self: "none"}),
            "BrowserSessionClosedError": type("BrowserSessionClosedError", (Exception,), {}),
            "RelaunchFailed": type("RelaunchFailed", (Exception,), {}),
            "ConfigurationError": ValueError,
            "click": mock.MagicMock(ClickException=type("ClickException", (Exception,), {})),
            "pre_submit_error_types": (ValueError,),
            "exit_code_for": lambda exc: 1,
            "Model": mock.MagicMock(from_cli=lambda x: x),
            "Aspect": mock.MagicMock(from_cli=lambda x: x),
            "UiMode": lambda x: x,
            "ImageRef": _ImgRefInc,
            "_classify_ref": lambda r: _ImgRefInc(name=r),
            "_enrich_uuid_refs": lambda refs, prof, project_id=None: [
                _ImgRefInc(name=x.name, local_path=str(fb_img_file)) for x in refs
            ],
            "ProjectInfo": lambda project_id, title="": mock.MagicMock(project_id=project_id, title=title),
            "GenerateImageRequest": _ImgReqInc,
            "resolve_and_apply": mock.AsyncMock(side_effect=lambda c, r, **kw: r),
            "wire_refresh_resolver": lambda *a, **kw: None,
            "OperationKind": mock.MagicMock(I2I=mock.MagicMock(value="i2i"), T2I=mock.MagicMock(value="t2i")),
            "record_failed_operation_safe": lambda *a, **kw: None,
            "legacy_exit_code_for": lambda exc: 1,
            "request_sent_by_exception": lambda *a, **kw: False,
            "logger": mock.MagicMock(),
        }
        res_inc_img, _ = asyncio.run(session_worker._handle_generate(
            {"job_id": "j_inc_1", "mode": "i2i", "prompt": "test", "count": 1, "refs": [uid_inc], "project_id": "p-inc"},
            client=_ClientIncFail(), recorder=mock.MagicMock(), profile_name="prof_inc",
            profile_dir=self.root, default_out_dir=self.root, rt=rt_inc,
        ))
        self.assertFalse(res_inc_img["ok"])
        self.assertEqual(res_inc_img["upload_tokens"], 1)
        self.assertFalse(res_inc_img["uploads_sent"])
        self.assertTrue(res_inc_img["upload_uncertain"])

        # 4b) 提交前 10m 窗已用 7/8 时：带已验证本地回退副本的 UUID 仍准确统计 fallback_uploads=1（供上传对账），但生成窗仅计 submit_tokens 故 7/8 在图片与视频侧均放行；达 8/8 时双侧均按 EXIT_TRAFFIC_CAP 拦截
        fb_sha = adapters.sha256_file(fb_img_file)
        db_fb_win = self.root / "r5_fb_win.db"
        self._create_mock_gflow_db(db_fb_win, [
            ("prof_win", "proj-win", uid_inc, "image", "ready", json.dumps({"display_name": "fb_ref"}), str(fb_img_file), None, "a-fbw", "2026-12-06T12:00:00Z", fb_sha),
        ])
        led_win = self.root / "r5_win_led.json"
        gov_win = guard.TrafficGovernor(led_win)
        now_w = time.time()
        for idx_w in range(7):
            gov_win.record_event(
                "image_t2i", "ep", f"w_{idx_w}", 0.0, "OK",
                recaptcha_tokens=1, submit_start_ts=now_w - 120.0 + idx_w, request_sent=True, chrome_launch=False,
            )
        pol_win = guard.TrafficPolicy(cross_modal_cooldown_sec=0.0, max_recaptcha_per_window=8, min_gap_sec=0.0)
        ok_iw_pass, _, _, rc_iw_pass, sum_iw_pass = gov_win.check_image_pre_submit(
            "image_i2i", "nano2", pol_win, has_uploads=False, est_uploads=0, fallback_uploads=1,
        )
        self.assertTrue(ok_iw_pass)
        self.assertEqual(rc_iw_pass, guard.EXIT_OK)
        self.assertEqual(sum_iw_pass["waf_request_tokens"], 1)
        self.assertEqual(sum_iw_pass["waf_upload_need"], 1)

        # 视频侧 _count_video_job_uuid_fallback_uploads 仍精确统计 1，check_pre_submit 在 7/8 时放行，8/8 时拦截
        v_fb_cnt = video_runner._count_video_job_uuid_fallback_uploads(
            {"gflow_args": ["video", "i2v", "walk", "-i", uid_inc]},
            profile="prof_win", db_path=db_fb_win, use_gflow_db=True,
        )
        self.assertEqual(v_fb_cnt, 1)
        ok_vw_pass, _, _, rc_vw_pass = gov_win.check_pre_submit(
            10.0, 0.0, pol_win, action="i2v", has_uploads=False, est_uploads=0, fallback_uploads=v_fb_cnt,
        )
        self.assertTrue(ok_vw_pass)
        self.assertEqual(rc_vw_pass, guard.EXIT_OK)
        # 补足第 8 次提交后（8/8），图片 CLI 与视频 check_pre_submit 均硬拦 EXIT_TRAFFIC_CAP
        gov_win.record_event(
            "image_t2i", "ep", "w_7", 0.0, "OK",
            recaptcha_tokens=1, submit_start_ts=now_w - 100.0, request_sent=True, chrome_launch=False,
        )
        work_win = self.root / "r5_work_win"
        jobs_win = self.root / "r5_jobs_win.json"
        jobs_win.write_text(json.dumps({"jobs": [
            {"job_id": "jw_fb", "prompt": "uuid with local fallback", "model": "nano2", "count": 1, "refs": [uid_inc]},
        ]}, ensure_ascii=False), encoding="utf-8")
        rc_wp, _, err_wp = _run_cli([
            "plan", "--work-dir", str(work_win), "--jobs-file", str(jobs_win),
            "--project-id", "proj-win", "--profile", "prof_win", "--gflow-db", str(db_fb_win), "--ledger-path", str(led_win),
        ])
        self.assertEqual(rc_wp, 0, err_wp)
        rc_wr_blk, _, err_wr_blk = _run_cli([
            "run", "--work-dir", str(work_win), "--session-mode", "warm", "--lock-path", str(self.lock),
            "--no-sleep", "--ledger-path", str(led_win),
        ])
        self.assertEqual(rc_wr_blk, guard.EXIT_TRAFFIC_CAP, err_wr_blk)
        self.assertIn("8/8", err_wr_blk)
        ok_vw_blk, _, reason_vw_blk, rc_vw_blk = gov_win.check_pre_submit(
            10.0, 0.0, pol_win, action="i2v", has_uploads=False, est_uploads=0, fallback_uploads=v_fb_cnt,
        )
        self.assertFalse(ok_vw_blk)
        self.assertEqual(rc_vw_blk, guard.EXIT_TRAFFIC_CAP)
        self.assertIn("8/8", reason_vw_blk)

        # 4c) 含 `--` 分隔符的 gflow_args 在项目改写、中性路径暂存、headed 改写、查询与 IPC 解析中严格保持选项在 `--` 之前
        zh_before = _make_pattern_png(self.root / "中文前帧" / "帧1.png", "a")
        zh_after_literal = _make_pattern_png(self.root / "中文提示词字面路径" / "不应暂存.png", "b")
        raw_dd_args = [
            "video", "i2v",
            f"--initial-frame={zh_before}",
            "--project=old-proj",
            "--transport=legacy",
            "--",
            "--project", "literal_prompt_token",
            "--initial-frame", str(zh_after_literal),
        ]
        rebound_dd = video_runner._replace_project_in_args(raw_dd_args, "proj-target-r5")
        dd_pos = rebound_dd.index("--")
        self.assertLess(rebound_dd.index("proj-target-r5"), dd_pos)
        self.assertEqual(rebound_dd[dd_pos + 1 :], ["--project", "literal_prompt_token", "--initial-frame", str(zh_after_literal)])
        self.assertEqual(video_runner._extract_flag_value(rebound_dd, "--project"), "proj-target-r5")

        headed_dd = video_runner._headed_video_args(rebound_dd)
        dd_pos_h = headed_dd.index("--")
        self.assertLess(headed_dd.index("--browser-visibility"), dd_pos_h)
        self.assertNotIn("--transport", headed_dd[:dd_pos_h])
        self.assertEqual(headed_dd[dd_pos_h + 1 :], ["--project", "literal_prompt_token", "--initial-frame", str(zh_after_literal)])

        up_dd: list[dict[str, Any]] = []
        with video_runner._stage_neutral_ref_args(rebound_dd, cache_dir=self.root / "dd_cache", upload_records=up_dd) as staged_dd:
            self.assertEqual(len(up_dd), 1)
            dd_pos_s = staged_dd.index("--")
            # `--` 之后的 str(zh_after_literal) 绝不被改写或暂存
            self.assertEqual(staged_dd[dd_pos_s + 1 :], ["--project", "literal_prompt_token", "--initial-frame", str(zh_after_literal)])
            ipc_dd = video_runner._gflow_args_to_video_worker_payload("S_DD", staged_dd, self.root / "raw_dd")
            self.assertEqual(ipc_dd["project_id"], "proj-target-r5")
            self.assertEqual(ipc_dd["prompt"], "--project")
            self.assertEqual(ipc_dd["upload_tokens"], 1)

    def _r6_fixture(
        self, root, module, mode, *, profiles=("",), ref="", db="none", registry_paths=False,
    ):
        """仅在当前临时目录建计划。run 可以完全省略账号、账本和锁三个选项。"""
        root.mkdir(parents=True, exist_ok=True)
        flags = ["--session-mode", mode, "--gflow-db", str(db)]
        if not registry_paths:
            flags += ["--ledger-path", str(root / "ledger.json")]
            if module is runner:
                flags += ["--lock-path", str(root / "run.lock")]
        if mode == "cold":
            stub = root / "mock_cli.py"
            stub.write_text("raise AssertionError('unexpected subprocess')", encoding="utf-8")
            flags += ["--gflow-bin", str(stub)]
        if module is runner:
            job = {"job_id": "S01", "prompt": "clouds", "model": "nano2", "count": 1, "refs": [ref] if ref else []}
            jobs = root / "jobs.json"
            jobs.write_text(json.dumps({"jobs": [job]}), encoding="utf-8")
            plan_flags = ["--profile", profiles[0]] if profiles[0] else []
            rc, _, err = _run_cli([
                "plan", "--work-dir", str(root), "--jobs-file", str(jobs), "--project-id", "fixture-project",
                "--gflow-db", str(db), "--ledger-path", str(root / "planning.json"), *plan_flags,
            ])
            self.assertEqual(rc, guard.EXIT_OK, err)
            paths = runner._work_paths(root)
            argv = ["run", "--work-dir", str(root), "--no-sleep", *flags]
        else:
            paths = video_runner.resolve_episode_paths(root, "ep99")
            jobs = []
            for index, profile in enumerate(profiles, 1):
                sid = f"S{index:02d}"
                output = Path(paths["raw_video_dir"]) / f"{sid}.mp4"
                subcmd = "i2v" if ref else "t2v"
                cli = ["video", subcmd, "clouds", "--project", "fixture-project", "--out-file", str(output)]
                if profile:
                    cli += ["--profile", profile]
                if ref:
                    cli += ["--initial-frame", ref]
                jobs.append({
                    "segment_id": sid, "actionable": True, "wave_id": 1, "mode": subcmd, "subcmd": subcmd,
                    "duration_sec": 8, "out_file": str(output), "model_alias": "veo31-fast",
                    "est_credits": 10, "project_id": "fixture-project", "gflow_args": cli,
                })
            guard.atomic_write_json(Path(paths["plan_path"]), {"ok": True, "episode": "ep99", "jobs": jobs})
            argv = [
                "run", "--project-root", str(root), "--episode", "ep99", "--skip-credit-probe",
                "--allow-over-project-cap", *flags,
            ]
        return module.build_parser().parse_args(argv), paths

    def test_r6_run_and_daemon_bind_plan_account_with_different_default(self):
        accounts = {
            name: {
                "proxy": "http://127.0.0.1:1",
                "ledger_path": str(self.root / name / "history.json"),
                "lock_path": str(self.root / name / "session.lock"),
            }
            for name in ("acct_A", "acct_B")
        }
        registry = self.root / "flow_accounts.json"
        guard.atomic_write_json(registry, {"accounts": accounts, "split_ledger_by_profile": True})
        self.enterContext(patch.dict(os.environ, {"FLOW_ACCOUNTS_CONFIG": str(registry), "GFLOW_CLI_PROFILE": "acct_B"}))
        self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected subprocess")))
        ledger = Path(accounts["acct_A"]["ledger_path"])
        lock_path = Path(accounts["acct_A"]["lock_path"])
        state_path = ledger.with_name("history_daemon_acct_A.json")
        probe = self.enterContext(patch.object(video_runner, "probe_video_daemon", return_value={"healthy": True}))
        stop = self.enterContext(patch.object(video_runner, "stop_video_daemon", return_value={"stopped": True}))
        for command in ("start", "status", "stop"):
            args = video_runner.build_parser().parse_args(["daemon", command, "--profile", "acct_A"])
            with patch.object(video_runner, "SingleFlightLock", wraps=guard.SingleFlightLock) as lock:
                self.assertEqual(args.func(args), guard.EXIT_OK)
                if command == "start":
                    lock.assert_called_once_with(lock_path)
            call = stop.call_args if command == "stop" else probe.call_args
            self.assertEqual(call.args[0], state_path)
            if command != "stop":
                self.assertEqual(call.kwargs["governor"].ledger_path, ledger)
        probe.return_value = None
        for module in (runner, video_runner):
            with self.subTest(runner=module.__name__):
                # 每次 run 的流量预算独立，避免上一种媒体的账本事件触发跨模态冷却。
                if ledger.is_file():
                    ledger.unlink()
                args, paths = self._r6_fixture(
                    self.root / module.__name__, module, "daemon", profiles=("acct_A",), registry_paths=True,
                )
                self.assertFalse(args.profile or args.ledger_path or getattr(args, "lock_path", ""))
                worker = mock.Mock(profile="acct_A", already_running=True, calls_sent=0, is_daemon=False, mock_ipc=False)
                generate = worker.generate if module is runner else worker.generate_video
                generate.side_effect = subprocess.TimeoutExpired("offline", 1)
                probe.reset_mock()
                with patch.object(guard, "SingleFlightLock", wraps=guard.SingleFlightLock) as lock, \
                     patch.object(video_runner.VideoDaemonSessionClient, "connect_or_start", return_value=worker) as start:
                    self.assertEqual(module.cmd_run(args), guard.EXIT_UNCERTAIN_IN_FLIGHT)
                self.assertEqual(lock.call_args_list, [
                    mock.call(Path(paths["state_path"]).with_suffix(".lock")), mock.call(lock_path),
                ])
                self.assertTrue(probe.called)
                for call in probe.call_args_list:
                    self.assertEqual(call.args[0], state_path)
                    self.assertEqual(call.kwargs["profile"], "acct_A")
                    self.assertEqual(call.kwargs["governor"].ledger_path, ledger)
                self.assertEqual(start.call_args.kwargs["state_path"], state_path)
                self.assertEqual(start.call_args.kwargs["profile"], "acct_A")
                self.assertEqual(start.call_args.kwargs["governor"].ledger_path, ledger)
                self.assertEqual(generate.call_args.args[0]["profile"], "acct_A")
                self.assertEqual(len(guard.TrafficGovernor(ledger).load()["events"]), 1)
                self.assertFalse(Path(accounts["acct_B"]["ledger_path"]).parent.exists())

    def test_r6_video_rejects_mixed_pending_profiles_before_submission(self):
        args, _ = self._r6_fixture(self.root / "mixed", video_runner, "warm", profiles=("acct_A", "acct_B"))
        with patch.object(video_runner, "_start_job_session") as start, \
             patch.object(guard, "SingleFlightLock") as lock, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(video_runner.cmd_run(args), guard.EXIT_VALIDATION_ERROR)
        self.assertIn("--segments", err.getvalue())
        self.assertIn("--wave", err.getvalue())
        lock.assert_not_called()
        start.assert_not_called()

    def _r6_verified_uuid(self):
        ref = "aaaaaaaa-0000-4000-8000-000000000001"
        image = _make_pattern_png(self.root / "verified.png")
        db = self.root / "verified.db"
        self._create_mock_gflow_db(db, [
            ("acct_A", "fixture-project", ref, "image", "ready", "{}", str(image), None),
        ])
        return ref, db

    def _r6_assert_upload_records(self, root, paths, module, event_name, tokens, sent, uncertain):
        events = guard.TrafficGovernor(root / "ledger.json").load()["events"]
        self.assertEqual(len(events), 1)
        state = json.loads(Path(paths["state_path"]).read_text(encoding="utf-8"))
        state_row = state["jobs" if module is runner else "segments"]["S01"]
        logs = [json.loads(line) for line in Path(paths["log_path"]).read_text(encoding="utf-8").splitlines()]
        matching = [row for row in logs if row["event"] == (event_name or events[0]["outcome"])]
        self.assertEqual(len(matching), 1, logs)
        for row in (events[0], state_row, matching[0]):
            self.assertEqual(row["upload_tokens"], tokens, row)
            self.assertIs(row["uploads_sent"], sent, row)
            self.assertIs(row["upload_uncertain"], uncertain, row)
        return events[0], state_row, matching[0]

    def test_r6_upload_estimate_after_worker_and_cold_timeouts(self):
        ref, db = self._r6_verified_uuid()
        self.enterContext(patch.object(video_runner, "probe_video_daemon", return_value=None))
        self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected subprocess")))
        for module in (runner, video_runner):
            for mode in ("warm", "cold"):
                for fallback in (True, False):
                    with self.subTest(runner=module.__name__, mode=mode, fallback=fallback):
                        root = self.root / f"{module.__name__}_{mode}_{fallback}"
                        args, paths = self._r6_fixture(
                            root, module, mode, profiles=("acct_A",), ref=ref, db=db if fallback else "none",
                        )
                        timeout = subprocess.TimeoutExpired("offline", 1)
                        worker = mock.Mock(profile="acct_A", already_running=True, calls_sent=0, is_daemon=False, mock_ipc=False)
                        generate = worker.generate if module is runner else worker.generate_video
                        generate.side_effect = timeout
                        factory = "_start_image_session" if module is runner else "_start_job_session"
                        with patch.object(module, factory, return_value=worker), patch.object(module, "_run_gflow", side_effect=timeout) as cold:
                            rc = module.cmd_run(args)
                        self.assertNotEqual(rc, guard.EXIT_OK)
                        (generate if mode == "warm" else cold).assert_called_once()
                        (cold if mode == "warm" else generate).assert_not_called()
                        self._r6_assert_upload_records(
                            root, paths, module, "TIMEOUT", int(fallback), None if fallback else False, fallback,
                        )

    def test_r6_cold_results_and_measured_worker_zero_with_uuid_fallback(self):
        ref, db = self._r6_verified_uuid()
        self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected subprocess")))
        self.enterContext(patch.object(video_runner, "probe_video_daemon", return_value=None))
        for module in (runner, video_runner):
            for mode, code, returned_profile in (("cold", 0, None), ("cold", 0, "acct_B"), ("cold", 6, None), ("warm", 0, "acct_A")):
                with self.subTest(runner=module.__name__, mode=mode, exit_code=code, profile=returned_profile):
                    root = self.root / f"{module.__name__}_{mode}_{code}_{returned_profile}"
                    args, paths = self._r6_fixture(root, module, mode, profiles=("acct_A",), ref=ref, db=db)
                    plan = json.loads(Path(paths["plan_path"]).read_text(encoding="utf-8"))
                    path = Path(plan["jobs"][0]["out_file"])
                    result = {"ok": True, "media_id": "media-S01", "project_id": "fixture-project"}
                    if returned_profile is not None:
                        result["profile"] = returned_profile
                    if module is runner:
                        if not code:
                            _make_pattern_png(path, "b")
                        cli_payload = {**result, "images": [{"local_path": str(path), "media_id": "media-S01"}]}
                        result.update(images=[str(path)], media_ids=["media-S01"])
                        factory = "_start_image_session"
                        event = "RECONCILE" if code else "DONE"
                    else:
                        if not code:
                            path.parent.mkdir(parents=True, exist_ok=True)
                            path.write_bytes(b"v" * 2048)
                        cli_payload = result.copy()
                        factory = "_start_job_session"
                        event = "SUBMIT_FAIL" if code else "SUBMIT_DONE"
                    completed = subprocess.CompletedProcess(
                        [], code, "" if code else json.dumps({"status": "ok", **cli_payload}), "RpcResponseUnavailableError" if code else "",
                    )
                    worker = mock.Mock(profile="acct_A", already_running=True, calls_sent=0, is_daemon=False, mock_ipc=False)
                    generate = worker.generate if module is runner else worker.generate_video
                    generate.return_value = {**result, "upload_tokens": 0, "uploads_sent": False, "upload_uncertain": False}
                    with patch.object(module, factory, return_value=worker), patch.object(module, "_run_gflow", return_value=completed) as cold:
                        rc = module.cmd_run(args)
                    (cold if mode == "cold" else generate).assert_called_once()
                    if returned_profile == "acct_B":
                        self.assertEqual(rc, guard.EXIT_UNCERTAIN_IN_FLIGHT)
                        state = json.loads(Path(paths["state_path"]).read_text(encoding="utf-8"))
                        row = state["jobs" if module is runner else "segments"]["S01"]
                        self.assertEqual(row["status"], "IN_FLIGHT_UNCERTAIN")
                        self.assertEqual(row["next_action"], "reconcile")
                        self.assertIs(row["request_sent"], True)
                        continue
                    self.assertEqual(rc == guard.EXIT_OK, code == 0)
                    if mode == "cold":
                        self._r6_assert_upload_records(root, paths, module, event, 1, None, True)
                    else:
                        self._r6_assert_upload_records(root, paths, module, event, 0, False, False)

    def test_r6_missing_profile_fails_before_work_and_on_success_receipt(self):
        self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected subprocess")))
        self.enterContext(patch.object(video_runner, "probe_video_daemon", return_value=None))
        self.enterContext(patch.object(runner, "resolve_effective_gflow_profile", return_value=""))
        self.enterContext(patch.object(video_runner, "_current_default_profile", return_value=""))
        for module in (runner, video_runner):
            root = self.root / module.__name__
            args, paths = self._r6_fixture(root, module, "warm")
            factory = "_start_image_session" if module is runner else "_start_job_session"
            with self.subTest(runner=module.__name__, stage="preflight"), \
                 patch.object(module, factory) as start, patch.object(module, "_run_gflow") as cold, \
                 contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(module.cmd_run(args), guard.EXIT_VALIDATION_ERROR)
                self.assertIn("--profile", err.getvalue())
                start.assert_not_called()
                cold.assert_not_called()
                self.assertFalse((root / "ledger.json").exists())

            # 用 mock IPC 穿过前置校验，分别投递缺失字段、空字符串；两者均不符合 mock 回执例外。
            for profile_fields in ({}, {"profile": ""}):
                with self.subTest(runner=module.__name__, receipt=profile_fields):
                    receipt_root = root / ("empty" if profile_fields else "missing")
                    args, paths = self._r6_fixture(receipt_root, module, "warm")
                    args.worker_mock_ipc = True
                    worker = mock.Mock(profile="", mock_ipc=False, already_running=True, calls_sent=0, is_daemon=False)
                    def receipt(payload, timeout):
                        result = {
                            "ok": True, "project_id": "fixture-project", "upload_tokens": 0,
                            "uploads_sent": False, "upload_uncertain": False, **profile_fields,
                        }
                        if module is runner:
                            path = _make_pattern_png(Path(payload["output_file"]))
                            result.update(images=[str(path)], media_ids=["media-S01"])
                        else:
                            path = Path(paths["raw_video_dir"]) / "S01.mp4"
                            path.write_bytes(b"v" * 2048)
                            result["media_id"] = "media-S01"
                        return result
                    generate = worker.generate if module is runner else worker.generate_video
                    generate.side_effect = receipt
                    with patch.object(module, factory, return_value=worker):
                        self.assertEqual(module.cmd_run(args), guard.EXIT_UNCERTAIN_IN_FLIGHT)
                    generate.assert_called_once()
                    state = json.loads(Path(paths["state_path"]).read_text(encoding="utf-8"))
                    row = state["jobs" if module is runner else "segments"]["S01"]
                    self.assertEqual(row["status"], "IN_FLIGHT_UNCERTAIN")
                    self.assertEqual(row["next_action"], "reconcile")
                    self.assertIs(row["request_sent"], True)

    def test_r6_cli_profile_option_boundary(self):
        cases = [
            (["image", "generate", "--", "--profile", "evil"], ""),
            (["image", "generate", "--", "--profile=evil"], ""),
            (["video", "t2v", "--profile", "real_a", "--", "--profile", "evil"], "real_a"),
            (["image", "generate", "--profile", "--", "evil"], ""),
            (["--profile=first", "--profile", "last"], "last"),
            (["--profile", "first", "--profile=last"], "last"),
            (["--project-name", "--profile", "literal"], ""),
            (["--project-name", "--profile=literal"], ""),
        ]
        for module in (runner, video_runner):
            for args, expected in cases:
                with self.subTest(runner=module.__name__, args=args):
                    self.assertEqual(module._extract_cli_profile(args), expected)

    def test_ipc_failure_without_upload_receipt_keeps_verified_fallback(self):
        ref, db = self._r6_verified_uuid()
        responses = {
            "eof": "", "invalid_json": "{broken", "non_object": "[]",
            "read_error": OSError("offline stream broke"),
            "unknown": json.dumps({"ok": False, "exit_code": 15, "request_sent": None}),
            "before_send": None,
        }
        self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected subprocess")))
        self.enterContext(patch.object(video_runner, "probe_video_daemon", return_value=None))
        for module in (runner, video_runner):
            factory = "_start_image_session" if module is runner else "_start_job_session"
            for mode in ("warm", "daemon"):
                for label, response in responses.items():
                    with self.subTest(module=module.__name__, mode=mode, failure=label), contextlib.ExitStack() as stack:
                        root = self.root / f"{module.__name__}_{mode}_{label}"
                        args, paths = self._r6_fixture(root, module, mode, profiles=("acct_A",), ref=ref, db=db)
                        if mode == "daemon":
                            worker = video_runner.VideoDaemonSessionClient(
                                state_path=root / "daemon.json", host="127.0.0.1", port=1,
                                token="fixture", profile="acct_A", already_running=True,
                            )
                            connection = stack.enter_context(patch.object(video_runner.socket, "create_connection"))
                            reader = connection.return_value.__enter__.return_value.makefile.return_value.__enter__.return_value
                            if response is None:
                                connection.side_effect = OSError("connection failed before send")
                            elif isinstance(response, OSError):
                                reader.readline.side_effect = response
                            else:
                                reader.readline.return_value = response
                        else:
                            cls = runner.WarmSessionClient if module is runner else video_runner.VideoWarmSessionClient
                            # 构造真实 JSONL 客户端，只替换其进程、stdin 与接收队列。
                            worker = cls.__new__(cls)
                            worker.profile = "acct_A"
                            worker.calls_sent = 0
                            worker._closed = False
                            worker.already_running = True
                            worker.mock_ipc = worker.is_daemon = False
                            worker.proc = mock.Mock()
                            worker._out_q = mock.Mock()
                            worker._stderr_lines = []
                            worker._wait_exit_code = mock.Mock(return_value=15)
                            worker.stderr_tail = mock.Mock(return_value="")
                            if response is None:
                                worker.proc.stdin = None
                            elif isinstance(response, OSError):
                                worker._out_q.get.side_effect = response
                            else:
                                worker._out_q.get.side_effect = [response or None]
                        worker.close = mock.Mock(return_value={"ok": True})
                        start = stack.enter_context(patch.object(module, factory, return_value=worker))
                        rc = module.cmd_run(args)
                        start.assert_called_once()
                        attempted = label != "before_send"
                        self.assertEqual(worker.calls_sent, int(attempted))
                        self.assertNotEqual(rc, guard.EXIT_OK)
                        event = None if module is runner else "SUBMIT_FAIL"
                        ledger, state, _ = self._r6_assert_upload_records(
                            root, paths, module, event, int(attempted), None if attempted else False, attempted,
                        )
                        self.assertEqual(ledger["submit_tokens"], int(attempted))
                        if attempted:
                            self.assertEqual(rc, guard.EXIT_UNCERTAIN_IN_FLIGHT)
                            self.assertEqual(state["status"], "IN_FLIGHT_UNCERTAIN")
                        else:
                            self.assertIs(state["request_sent"], False)

    def test_video_invalid_output_preserves_successful_operation_for_reconciliation(self):
        self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected subprocess")))
        self.enterContext(patch.object(video_runner, "probe_video_daemon", return_value=None))
        for length, quote in ((None, 3.5), (1024, None)):
            with self.subTest(output_size=length):
                root = self.root / f"invalid_{length}"
                args, paths = self._r6_fixture(root, video_runner, "warm", profiles=("acct_A",))
                output = Path(paths["raw_video_dir"]) / "S01.mp4"
                if length is not None:
                    output.parent.mkdir(parents=True, exist_ok=True)
                    output.write_bytes(b"x" * length)
                worker = mock.Mock(profile="acct_A", already_running=True, calls_sent=0, mock_ipc=False, is_daemon=False)
                worker.generate_video.return_value = {
                    "ok": True, "request_sent": True, "profile": "acct_A", "project_id": "fixture-project",
                    "media_id": "remote-media", "workflow_id": "remote-workflow", "quoted_credits": quote,
                    "upload_tokens": 1, "uploads_sent": True, "upload_uncertain": False,
                }
                with patch.object(video_runner, "_start_job_session", return_value=worker):
                    self.assertEqual(video_runner.cmd_run(args), guard.EXIT_UNCERTAIN_IN_FLIGHT)
                ledger, state, log = self._r6_assert_upload_records(
                    root, paths, video_runner, "OUTPUT_INVALID", 1, True, False,
                )
                spent = quote if quote is not None else 10.0  # plan.est_credits
                for row in (ledger, state, log):
                    self.assertEqual(row["profile"], "acct_A")
                    self.assertEqual(row["next_action"], "reconcile")
                    self.assertEqual(row["media_id"], "remote-media")
                    self.assertEqual(row["workflow_id"], "remote-workflow")
                    self.assertEqual(row["credits_used"], spent)
                    self.assertEqual(row["quoted_credits"], quote)
                self.assertEqual(ledger["outcome"], "OUTPUT_INVALID")
                self.assertEqual(ledger["credits"], spent)
                self.assertEqual(ledger["exit_code"], guard.EXIT_UNCERTAIN_IN_FLIGHT)
                self.assertIs(ledger["request_sent"], True)
                self.assertEqual((ledger["recaptcha_tokens"], ledger["submit_tokens"]), (1, 1))
                self.assertEqual(state["status"], "IN_FLIGHT_UNCERTAIN")

    def test_shared_state_lock_blocks_other_account_and_preserves_fresh_state(self):
        self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected subprocess")))
        self.enterContext(patch.object(video_runner, "probe_video_daemon", return_value=None))
        for module in (runner, video_runner):
            root = self.root / module.__name__
            args, paths = self._r6_fixture(root, module, "warm")
            args.profile = "acct_B"
            account_b = module._flow_lock_path(args, module._get_governor(args, profile="acct_B"), profile="acct_B")
            state_path = Path(paths["state_path"])
            shared = state_path.with_suffix(".lock")
            account_a = root / "acct_A.lock"
            factory = "_start_image_session" if module is runner else "_start_job_session"
            key = "jobs" if module is runner else "segments"
            initial = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {key: {}}
            with self.subTest(module=module.__name__, stage="contention"):
                self.assertEqual(len({shared, account_a, account_b}), 3)
                with guard.flow_state_locks(account_a, state_path), patch.object(module, factory) as start:
                    metadata = json.loads(shared.read_text(encoding="utf-8"))
                    metadata["ts"] -= 7200  # 持有进程仍存活，旧时间戳不能让另一账号抢锁。
                    guard.atomic_write_json(shared, metadata)
                    with self.assertRaises(RuntimeError) as error:
                        module.cmd_run(args)
                    self.assertIn(str(shared), str(error.exception))
                    self.assertTrue(shared.exists())
                    self.assertFalse(account_b.exists())
                    start.assert_not_called()
                self.assertFalse(shared.exists())
                with guard.flow_state_locks(shared, state_path):
                    self.assertTrue(shared.exists())
                self.assertFalse(shared.exists())

            acquire = guard.SingleFlightLock.acquire
            for status, force in (("DONE", False), ("DONE", True), ("UPSCALED", False), ("IN_FLIGHT_UNCERTAIN", False)):
                with self.subTest(module=module.__name__, status=status, force=force):
                    args.force = force
                    guard.atomic_write_json(state_path, initial)
                    latest = {**initial, key: {**initial[key], "S01": {"status": status, "profile": "acct_A"}}}
                    def acquire_after_other_writer(lock):
                        if lock.lock_path == shared:
                            guard.atomic_write_json(state_path, latest)
                        return acquire(lock)
                    with patch.object(guard.SingleFlightLock, "acquire", acquire_after_other_writer), \
                         patch.object(module, factory) as start:
                        rc = module.cmd_run(args)
                    expected = guard.EXIT_UNCERTAIN_IN_FLIGHT if status == "IN_FLIGHT_UNCERTAIN" else guard.EXIT_OK
                    self.assertEqual(rc, expected)
                    self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))[key], latest[key])
                    start.assert_not_called()

    def test_qc_character_and_upscale_writers_obey_shared_state_lock(self):
        self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected subprocess")))
        for module in (runner, video_runner):
            root = self.root / module.__name__
            _, paths = self._r6_fixture(root, module, "warm")
            state_path = Path(paths["state_path"])
            row = {"status": "DONE", "profile": "acct_B", "project_id": "fixture-project", "media_id": "remote-id"}
            if module is runner:
                original = {"jobs": {"S01": row}}
                location = ["--work-dir", str(root)]
                qc_result = root / "qc.json"
                guard.atomic_write_json(qc_result, {"S01": {"qc_status": "PASS"}})
                commands = [
                    (module.cmd_qc_prep, ["qc-prep", "--apply-qc-result", str(qc_result)]),
                    (module.cmd_upscale, ["upscale", "--scale", "2k"]),
                ]
            else:
                original = {"segments": {"S01": row}, "characters": {}}
                location = ["--project-root", str(root), "--episode", "ep99"]
                guard.atomic_write_json(Path(paths["manifest_path"]), {"flow_character_cards": [{"role": "fixture"}]})
                commands = [(module.cmd_setup_characters, ["setup-characters"]), (module.cmd_upscale, ["upscale"])]
            guard.atomic_write_json(state_path, original)
            with guard.flow_state_locks(root / "acct_A.lock", state_path):
                for run, command in commands:
                    with self.subTest(module=module.__name__, action=command[0]):
                        args = module.build_parser().parse_args([
                            *command, *location, "--profile", "acct_B", "--ledger-path", str(root / "acct_B.json"),
                        ])
                        with self.assertRaises(RuntimeError) as error:
                            run(args)
                        self.assertIn(str(state_path.with_suffix(".lock")), str(error.exception))
                        self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), original)

    def test_sync_index_and_rebind_plan_obey_shared_state_lock(self):
        self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected subprocess")))
        root = self.root / "video_index_lock"
        _, paths = self._r6_fixture(root, video_runner, "warm")
        state_path = Path(paths["state_path"])
        index_path = Path(paths["project_index_path"])
        plan_path = Path(paths["plan_path"])
        shared_lock = state_path.with_suffix(".lock").resolve()
        original_index = {
            "schema_version": 1,
            "episode": "ep99",
            "project_root": str(root),
            "active_project_id": "proj-old",
            "projects": {
                "proj-old": {"project_id": "proj-old", "status": "active", "segments": ["S01"], "submitted_count": 1, "note": "orig"},
            },
            "segment_to_project": {"S01": "proj-old"},
        }
        guard.atomic_write_json(index_path, original_index)
        original_plan = json.loads(plan_path.read_text(encoding="utf-8"))

        sync_args = video_runner.build_parser().parse_args([
            "sync-index", "--project-root", str(root), "--episode", "ep99",
            "--archive-project", "proj-old", "--note", "archived-by-sync",
        ])
        rebind_args = video_runner.build_parser().parse_args([
            "rebind-plan", "--project-root", str(root), "--episode", "ep99",
            "--project-id", "proj-new", "--ledger-path", str(root / "acct_B.json"),
        ])
        rebind_dry_args = video_runner.build_parser().parse_args([
            "rebind-plan", "--project-root", str(root), "--episode", "ep99",
            "--project-id", "proj-new", "--dry-run", "--ledger-path", str(root / "acct_B.json"),
        ])

        with guard.flow_state_locks(root / "acct_A.lock", state_path):
            with self.assertRaises(RuntimeError) as err_sync:
                video_runner.cmd_sync_index(sync_args)
            self.assertIn(str(shared_lock), str(err_sync.exception))
            self.assertEqual(json.loads(index_path.read_text(encoding="utf-8")), original_index)

            with self.assertRaises(RuntimeError) as err_rebind:
                video_runner.cmd_rebind_plan(rebind_args)
            self.assertIn(str(shared_lock), str(err_rebind.exception))
            self.assertEqual(json.loads(plan_path.read_text(encoding="utf-8")), original_plan)

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(video_runner.cmd_rebind_plan(rebind_dry_args), guard.EXIT_OK)
            self.assertEqual(json.loads(plan_path.read_text(encoding="utf-8")), original_plan)

        # 验证 sync-index 在获取共享状态锁后再读取快照，不会用锁前旧快照覆盖期间落盘的新增项目。
        orig_acquire = guard.SingleFlightLock.acquire

        def inject_project_before_lock(lock):
            if lock.lock_path == shared_lock:
                cur = json.loads(index_path.read_text(encoding="utf-8"))
                cur["projects"]["proj-concurrent"] = {
                    "project_id": "proj-concurrent", "status": "active", "segments": [], "submitted_count": 0, "note": "fresh",
                }
                guard.atomic_write_json(index_path, cur)
            return orig_acquire(lock)

        with patch.object(guard.SingleFlightLock, "acquire", inject_project_before_lock), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(video_runner.cmd_sync_index(sync_args), guard.EXIT_OK)
        self.assertFalse(shared_lock.exists())
        updated_index = json.loads(index_path.read_text(encoding="utf-8"))
        self.assertEqual(updated_index["projects"]["proj-old"]["status"], "archived")
        self.assertEqual(updated_index["projects"]["proj-old"]["note"], "archived-by-sync")
        self.assertIn("proj-concurrent", updated_index["projects"])

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(video_runner.cmd_rebind_plan(rebind_args), guard.EXIT_OK)
        self.assertFalse(shared_lock.exists())
        rebound_plan = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(rebound_plan["jobs"][0]["project_id"], "proj-new")

    def test_plan_write_locking_and_run_stale_plan_snapshot_guard(self):
        self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected subprocess")))
        self.enterContext(patch.object(video_runner, "probe_video_daemon", return_value=None))

        # 1) 视频 cmd_plan 与 cmd_run --rebuild-plan 在工作目录状态锁被持有时拒绝覆写 plan
        v_root = self.root / "video_plan_lock"
        v_args, v_paths = self._r6_fixture(v_root, video_runner, "warm", profiles=("acct_A",))
        v_state_path = Path(v_paths["state_path"])
        v_plan_path = Path(v_paths["plan_path"])
        v_lock = v_state_path.with_suffix(".lock").resolve()
        v_orig_plan = json.loads(v_plan_path.read_text(encoding="utf-8"))
        v_plan_args = video_runner.build_parser().parse_args([
            "plan", "--project-root", str(v_root), "--episode", "ep99", "--ledger-path", str(v_root / "acct_A.json"),
        ])
        v_args.rebuild_plan = True
        with guard.flow_state_locks(v_root / "acct_A.lock", v_state_path):
            with self.assertRaises(RuntimeError) as err_vp:
                video_runner.cmd_plan(v_plan_args)
            self.assertIn(str(v_lock), str(err_vp.exception))
            self.assertEqual(json.loads(v_plan_path.read_text(encoding="utf-8")), v_orig_plan)

            with self.assertRaises(RuntimeError) as err_vr:
                video_runner.cmd_run(v_args)
            self.assertIn(str(v_lock), str(err_vr.exception))
            self.assertEqual(json.loads(v_plan_path.read_text(encoding="utf-8")), v_orig_plan)
        v_args.rebuild_plan = False

        # 2) 图像 cmd_plan 在工作目录状态锁被持有时拒绝覆写 plan
        i_root = self.root / "image_plan_lock"
        i_args, i_paths = self._r6_fixture(i_root, runner, "warm", profiles=("acct_A",))
        i_state_path = Path(i_paths["state_path"])
        i_plan_path = Path(i_paths["plan_path"])
        i_lock = i_state_path.with_suffix(".lock").resolve()
        i_orig_plan = json.loads(i_plan_path.read_text(encoding="utf-8"))
        manifest = i_root / "jobs.json"
        guard.atomic_write_json(manifest, {
            "jobs": [{"job_id": "S01", "prompt": "new prompt", "model": "nano2", "out_file": str(i_root / "out.png")}],
        })
        i_plan_args = runner.build_parser().parse_args([
            "plan", "--jobs-file", str(manifest), "--work-dir", str(i_root),
            "--profile", "acct_A", "--ledger-path", str(i_root / "acct_A.json"), "--no-gflow-db-reuse",
        ])
        with guard.flow_state_locks(i_root / "acct_A.lock", i_state_path):
            with self.assertRaises(RuntimeError) as err_ip:
                runner.cmd_plan(i_plan_args)
            self.assertIn(str(i_lock), str(err_ip.exception))
            self.assertEqual(json.loads(i_plan_path.read_text(encoding="utf-8")), i_orig_plan)

        # 3) 视频与图像 cmd_run 在拿锁前 plan 被并发改写（项目/账号变更），拿锁后必中止执行、不启 worker、不污染 state
        orig_acquire = guard.SingleFlightLock.acquire
        for module, args, paths in ((video_runner, v_args, v_paths), (runner, i_args, i_paths)):
            with self.subTest(module=module.__name__):
                state_path = Path(paths["state_path"])
                plan_path = Path(paths["plan_path"])
                shared_lock = state_path.with_suffix(".lock").resolve()
                before_state = state_path.read_text(encoding="utf-8") if state_path.exists() else None
                factory = "_start_image_session" if module is runner else "_start_job_session"

                def mutate_plan_before_lock(lock, _plan_path=plan_path, _shared=shared_lock):
                    if lock.lock_path == _shared:
                        cur = json.loads(_plan_path.read_text(encoding="utf-8"))
                        cur["project_id"] = "proj-rebound-concurrently"
                        if cur.get("jobs"):
                            cur["jobs"][0]["project_id"] = "proj-rebound-concurrently"
                        guard.atomic_write_json(_plan_path, cur)
                    return orig_acquire(lock)

                with patch.object(guard.SingleFlightLock, "acquire", mutate_plan_before_lock), \
                     patch.object(module, factory) as start, \
                     contextlib.redirect_stderr(io.StringIO()) as err:
                    rc = module.cmd_run(args)
                self.assertEqual(rc, guard.EXIT_VALIDATION_ERROR)
                self.assertIn("已变更", err.getvalue())
                start.assert_not_called()
                after_state = state_path.read_text(encoding="utf-8") if state_path.exists() else None
                self.assertEqual(after_state, before_state)

    def test_single_flight_lock_reclaim_crash_recovery_and_live_protection(self):
        live_pid = os.getpid()
        dead_lock_pid = live_pid + 100001
        now = guard.now_ts()

        def write_dead_main_lock(lock_path: Path) -> None:
            guard.atomic_write_json(lock_path, {"pid": dead_lock_pid, "created_at": guard.iso_now(), "ts": now - 10.0})

        with patch.object(guard, "_pid_alive", side_effect=lambda p: int(p) == live_pid):
            # 1) 历史残留的 .reclaim（死亡 PID、空文件、残缺 JSON、损坏非 UTF-8 字节）均立即自愈回收失效主锁
            corrupt_samples = (
                ("dead_pid_json", json.dumps({"pid": live_pid + 100002, "ts": now - 1.0}).encode("utf-8")),
                ("empty", b""),
                ("truncated_json", b"{broken"),
                ("invalid_utf8", b"\xff\xfe\x00\x80not-utf8"),
            )
            for label, payload in corrupt_samples:
                with self.subTest(preexisting_reclaim=label):
                    lock1 = self.root / f"reclaim_recover_{label}.lock"
                    claim1 = lock1.with_name(lock1.name + ".reclaim")
                    write_dead_main_lock(lock1)
                    claim1.write_bytes(payload)
                    with guard.SingleFlightLock(lock1):
                        self.assertEqual(json.loads(lock1.read_text(encoding="utf-8"))["pid"], live_pid)
                    self.assertFalse(lock1.exists())

            # 2) 主锁本身包含损坏的非 UTF-8 字节时，安全捕获 UnicodeDecodeError 并 fail-closed 拒绝抢占
            lock_bad = self.root / "corrupt_main_utf8.lock"
            lock_bad.write_bytes(b"\xff\xfe\x00\x80corrupt-lock")
            self.assertEqual(guard.SingleFlightLock._inspect_lock_file(lock_bad, 3600.0), (-1, False))
            with self.assertRaises(RuntimeError):
                with guard.SingleFlightLock(lock_bad):
                    pass
            self.assertEqual(lock_bad.read_bytes(), b"\xff\xfe\x00\x80corrupt-lock")

            # 3) 活进程/活句柄持有内核回收互斥锁时，竞争者严禁回收主锁；释放后立即恢复
            lock_busy = self.root / "reclaim_busy.lock"
            claim_busy = lock_busy.with_name(lock_busy.name + ".reclaim")
            write_dead_main_lock(lock_busy)
            with guard._acquire_reclaim_mutex(claim_busy) as held:
                self.assertTrue(held)
                with self.assertRaises(RuntimeError):
                    with guard.SingleFlightLock(lock_busy):
                        pass
                self.assertEqual(json.loads(lock_busy.read_text(encoding="utf-8"))["pid"], dead_lock_pid)
            with guard.SingleFlightLock(lock_busy):
                self.assertEqual(json.loads(lock_busy.read_text(encoding="utf-8"))["pid"], live_pid)
            self.assertFalse(lock_busy.exists())

            # 4) 真实子进程持有内核回收锁后被强杀（模拟 SIGKILL/TerminateProcess），内核自动释锁并立即自愈
            lock_crash = self.root / "reclaim_crash_proc.lock"
            claim_crash = lock_crash.with_name(lock_crash.name + ".reclaim")
            write_dead_main_lock(lock_crash)
            helper_code = (
                "import sys, time\n"
                f"sys.path.insert(0, {str(Path(guard.__file__).parent)!r})\n"
                "from pathlib import Path\n"
                "import flow_traffic_guard as g\n"
                f"with g._acquire_reclaim_mutex(Path({str(claim_crash)!r})) as ok:\n"
                "    print('LOCKED' if ok else 'FAIL', flush=True)\n"
                "    time.sleep(60)\n"
            )
            proc = subprocess.Popen(
                [sys.executable, "-B", "-c", helper_code],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                ready = proc.stdout.readline().strip() if proc.stdout else ""
                self.assertEqual(ready, "LOCKED")
                with self.assertRaises(RuntimeError):
                    with guard.SingleFlightLock(lock_crash):
                        pass
                self.assertEqual(json.loads(lock_crash.read_text(encoding="utf-8"))["pid"], dead_lock_pid)
                proc.kill()
                proc.wait(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
            with guard.SingleFlightLock(lock_crash):
                self.assertEqual(json.loads(lock_crash.read_text(encoding="utf-8"))["pid"], live_pid)
            self.assertFalse(lock_crash.exists())

            # 5) 回收期间主锁已被活进程接管时，绝不误删活主锁
            lock6 = self.root / "reclaim_raced_live_owner.lock"
            write_dead_main_lock(lock6)
            inst6 = guard.SingleFlightLock(lock6)
            orig_owner_status = inst6._owner_status
            calls = {"n": 0}

            def owner_status_turns_live():
                calls["n"] += 1
                if calls["n"] == 2:
                    guard.atomic_write_json(lock6, {"pid": live_pid, "created_at": guard.iso_now(), "ts": now})
                return orig_owner_status()

            with patch.object(inst6, "_owner_status", side_effect=owner_status_turns_live):
                with self.assertRaises(RuntimeError):
                    inst6.acquire()
            self.assertEqual(json.loads(lock6.read_text(encoding="utf-8"))["pid"], live_pid)

            # 6) POSIX 分支核验：flock 互斥 + inode 一致性校验 + 永不 unlink .reclaim
            import types
            claim_posix = self.root / "posix_mutex.lock.reclaim"
            fake_fcntl_ops: list[int] = []

            class _FakeFcntl:
                LOCK_EX = 2
                LOCK_NB = 4
                LOCK_UN = 8

                def __init__(self, fail_busy: bool = False) -> None:
                    self.fail_busy = fail_busy

                def flock(self, fd: int, op: int) -> None:
                    fake_fcntl_ops.append(op)
                    if self.fail_busy and (op & self.LOCK_EX):
                        raise BlockingIOError("busy")

            orig_stat = os.stat

            def _stat_for_claim(target_ino: int):
                def _wrapped(path_arg, *a, **kw):
                    if str(path_arg) == str(claim_posix):
                        return types.SimpleNamespace(st_dev=1, st_ino=target_ino)
                    return orig_stat(path_arg, *a, **kw)
                return _wrapped

            with patch.object(guard.os, "name", "posix"):
                fake_fcntl_ops.clear()
                with patch.dict(sys.modules, {"fcntl": _FakeFcntl(fail_busy=False)}), \
                     patch.object(guard.os, "fstat", return_value=types.SimpleNamespace(st_dev=1, st_ino=100)), \
                     patch.object(guard.os, "stat", side_effect=_stat_for_claim(100)):
                    with guard._acquire_reclaim_mutex(claim_posix) as ok:
                        self.assertTrue(ok)
                    self.assertTrue(claim_posix.exists())
                self.assertEqual(fake_fcntl_ops, [_FakeFcntl.LOCK_EX | _FakeFcntl.LOCK_NB, _FakeFcntl.LOCK_UN])

                fake_fcntl_ops.clear()
                with patch.dict(sys.modules, {"fcntl": _FakeFcntl(fail_busy=True)}):
                    with guard._acquire_reclaim_mutex(claim_posix) as ok:
                        self.assertFalse(ok)
                self.assertEqual(fake_fcntl_ops, [_FakeFcntl.LOCK_EX | _FakeFcntl.LOCK_NB])

                fake_fcntl_ops.clear()
                with patch.dict(sys.modules, {"fcntl": _FakeFcntl(fail_busy=False)}), \
                     patch.object(guard.os, "fstat", return_value=types.SimpleNamespace(st_dev=1, st_ino=100)), \
                     patch.object(guard.os, "stat", side_effect=_stat_for_claim(200)):
                    with guard._acquire_reclaim_mutex(claim_posix) as ok:
                        self.assertFalse(ok)
                self.assertEqual(fake_fcntl_ops, [_FakeFcntl.LOCK_EX | _FakeFcntl.LOCK_NB, _FakeFcntl.LOCK_UN])

    def test_anti_bot_stripped_and_clean_tab_recycle(self) -> None:
        """确认去反机器识别分支已彻底移除 B 类反检测函数，同时标准热页签回收与 WAF 门禁完好。"""
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        for attr in dir(guard):
            low = attr.lower()
            self.assertFalse(
                any(
                    k in low
                    for k in (
                        "anti_mech",
                        "headless_cookie",
                        "warmup_flow",
                        "recaptcha_ready",
                        "recaptcha_age",
                        "recaptcha_eval",
                        "eval_recaptcha",
                        "dwell",
                    )
                ),
                f"B 类反机器符号不应存在: {attr}",
            )
        self.assertEqual(guard.FLOW_RUNTIME_ENV.get("GFLOW_CLI_BROWSER_ENGINE"), "playwright")

        class _Page:
            def __init__(self, tag: str) -> None:
                self.tag = tag
                self.closed = False

            async def close(self) -> None:
                self.closed = True

        async def _run() -> dict[str, Any]:
            old_page = _Page("old")
            new_page = _Page("new")
            context = SimpleNamespace(new_page=AsyncMock(return_value=new_page))
            queue: asyncio.Queue[Any] = asyncio.Queue()
            queue.put_nowait(old_page)
            transport = SimpleNamespace(
                _page=old_page,
                _generate_lock=asyncio.Lock(),
                _deferred_park_pending=True,
            )
            gate = asyncio.Event()
            gate.set()
            client = SimpleNamespace(
                _context=context,
                _page_queue=queue,
                _page=old_page,
                _pages=[old_page],
                transport=transport,
                _relaunch_gate=gate,
                _relaunch_lock=asyncio.Lock(),
                _unusable=False,
                settings=SimpleNamespace(concurrency=1),
            )
            res = await guard.rotate_warm_page(
                client,
                reason="idle_recycle",
                cooldown_min_sec=0.01,
                cooldown_max_sec=0.02,
                force_cooldown=True,
            )
            self.assertTrue(old_page.closed)
            self.assertIs(client._page, new_page)
            self.assertIs(transport._page, new_page)
            self.assertFalse(transport._deferred_park_pending)
            self.assertEqual(queue.qsize(), 1)
            return res

        result = asyncio.run(_run())
        self.assertTrue(result["rotated"])
        self.assertEqual(result["closed_old_pages"], 1)
        self.assertGreaterEqual(result["cooldown_sec"], 0.01)
        self.assertEqual(guard.FLOW_SESSION_STARTUP_WAIT_MIN_SEC, 10.0)
        self.assertEqual(guard.FLOW_SESSION_STARTUP_WAIT_MAX_SEC, 16.0)
        self.assertEqual(guard.FLOW_TAB_ROTATE_COOLDOWN_MIN_SEC, 12.0)
        self.assertEqual(guard.FLOW_TAB_ROTATE_COOLDOWN_MAX_SEC, 22.0)
        self.assertEqual(guard.FLOW_PROJECT_OPEN_WAIT_MIN_SEC, 8.5)
        self.assertEqual(guard.FLOW_PROJECT_OPEN_WAIT_MAX_SEC, 15.0)
        self.assertEqual(guard.FLOW_POST_UPLOAD_WAIT_MIN_SEC, 3.5)
        self.assertEqual(guard.FLOW_POST_UPLOAD_WAIT_MAX_SEC, 7.5)
        self.assertEqual(guard.FLOW_POST_PROMPT_WAIT_MIN_SEC, 2.5)
        self.assertEqual(guard.FLOW_POST_PROMPT_WAIT_MAX_SEC, 5.5)
        self.assertEqual(guard.FLOW_MIN_PAGE_STAY_BEFORE_SUBMIT_MIN_SEC, 14.0)
        self.assertEqual(guard.FLOW_MIN_PAGE_STAY_BEFORE_SUBMIT_MAX_SEC, 22.0)
        self.assertTrue(callable(guard.install_gflow_client_pacing))
        self.assertNotIn("warmup_moves", result)
        self.assertNotIn("warmup_scrolls", result)

    def test_client_pacing_pure_wait_conversion_and_cancel_cleanup(self) -> None:
        """验证纯等待换算包装（零鼠标/零 DOM 探测）与换页取消清理均生效。"""
        import asyncio
        import sys
        import types
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        class _PlaywrightFakePage:
            __module__ = "playwright.async_api._generated"

            def __init__(self, url: str = "https://flow.google.com/project/proj1234") -> None:
                self.url = url
                self.closed = False

            async def close(self) -> None:
                self.closed = True

        # 1) 验证 install_gflow_client_pacing 的 5 项纯等待/防刷包装（用独立 fake gflow_cli 模块）
        park_calls: list[str] = []

        class _UiSessionMixin:
            async def _park_composer_page(self, page: Any, *, event: str) -> None:
                park_calls.append(event)

        class _EditorGateMixin:
            async def ensure_editor(self, page: Any, project_id: str, *, timeout_s: float = 30.0) -> str:
                return "composer"

        class _UploadFrameMixin:
            async def _upload_via_toolbar(self, page: Any, project_id: str, image_path: Any) -> str:
                return "mid-frame-1"

        class _ImageGenerationMixin:
            def __init__(self, page: Any, uploader: _UploadFrameMixin | None = None) -> None:
                self._page = page
                self._uploader = uploader

            async def upload_reference(self, *, project_id: str, path: Any) -> dict[str, str]:
                if self._uploader is not None:
                    await self._uploader._upload_via_toolbar(self._page, project_id, path)
                return {"id": "ref-1"}

        class _SubmitObserveMixin:
            async def send_prompt(self, page: Any, prompt: str, *, append: bool = False) -> None:
                return None

        class _GenerationSurface:
            async def download_image(self, image: Any, out_path: Any) -> Any:
                return out_path

        mod_root = types.ModuleType("gflow_cli")
        mod_api = types.ModuleType("gflow_cli.api")
        mod_gen = types.ModuleType("gflow_cli.api._flow_generation")
        mod_gen.GenerationSurface = _GenerationSurface  # type: ignore[attr-defined]
        mod_tr = types.ModuleType("gflow_cli.api.transports")
        mod_sess = types.ModuleType("gflow_cli.api.transports._ui_session")
        mod_sess.UiSessionMixin = _UiSessionMixin  # type: ignore[attr-defined]
        mod_gate = types.ModuleType("gflow_cli.api.transports._mc_editor_gate")
        mod_gate.EditorGateMixin = _EditorGateMixin  # type: ignore[attr-defined]
        mod_img = types.ModuleType("gflow_cli.api.transports._ui_image")
        mod_img.ImageGenerationMixin = _ImageGenerationMixin  # type: ignore[attr-defined]
        mod_uframe = types.ModuleType("gflow_cli.api.transports._mc_upload_frame")
        mod_uframe.UploadFrameMixin = _UploadFrameMixin  # type: ignore[attr-defined]
        mod_sub = types.ModuleType("gflow_cli.api.transports._mc_submit_observe")
        mod_sub.SubmitObserveMixin = _SubmitObserveMixin  # type: ignore[attr-defined]
        mod_common = types.ModuleType("gflow_cli.api.transports._mc_common")
        mod_common.EXISTING_REF_WAIT_S = 90.0  # type: ignore[attr-defined]
        mod_common.EXISTING_REF_RELOAD_PAUSE_S = 5.0  # type: ignore[attr-defined]
        mod_api._flow_generation = mod_gen  # type: ignore[attr-defined]
        mod_tr._ui_session = mod_sess  # type: ignore[attr-defined]
        mod_tr._mc_editor_gate = mod_gate  # type: ignore[attr-defined]
        mod_tr._ui_image = mod_img  # type: ignore[attr-defined]
        mod_tr._mc_upload_frame = mod_uframe  # type: ignore[attr-defined]
        mod_tr._mc_submit_observe = mod_sub  # type: ignore[attr-defined]
        mod_tr._mc_common = mod_common  # type: ignore[attr-defined]

        fake_mods = {
            "gflow_cli": mod_root,
            "gflow_cli.api": mod_api,
            "gflow_cli.api._flow_generation": mod_gen,
            "gflow_cli.api.transports": mod_tr,
            "gflow_cli.api.transports._ui_session": mod_sess,
            "gflow_cli.api.transports._mc_editor_gate": mod_gate,
            "gflow_cli.api.transports._ui_image": mod_img,
            "gflow_cli.api.transports._mc_upload_frame": mod_uframe,
            "gflow_cli.api.transports._mc_submit_observe": mod_sub,
            "gflow_cli.api.transports._mc_common": mod_common,
        }

        async def _exercise_pacing() -> list[float]:
            sleeps: list[float] = []

            async def _fake_sleep(sec: float) -> None:
                sleeps.append(float(sec))

            with patch.dict(sys.modules, fake_mods), patch("asyncio.sleep", side_effect=_fake_sleep):
                applied = guard.install_gflow_client_pacing()
                self.assertTrue(all(applied.values()), applied)
                self.assertEqual(mod_common.EXISTING_REF_WAIT_S, 18.0)
                self.assertEqual(mod_common.EXISTING_REF_RELOAD_PAUSE_S, 6.5)

                page = _PlaywrightFakePage()
                gate = _EditorGateMixin()
                sess = _UiSessionMixin()
                uframe = _UploadFrameMixin()
                img = _ImageGenerationMixin(page, uploader=uframe)
                sub = _SubmitObserveMixin()

                # 首次进项目页 -> 触发 8.5–15.0s；同页重复进入不重复等待
                await gate.ensure_editor(page, "proj1234")
                await gate.ensure_editor(page, "proj1234")
                self.assertEqual(len(sleeps), 1)
                self.assertTrue(8.5 <= sleeps[0] <= 15.0, sleeps)

                # 生图嵌套调用 _upload_via_toolbar 时仅等 1 次（3.5–7.5s，绝不双等），且同项目上传免退空
                await img.upload_reference(project_id="proj1234", path="a.png")
                await sess._park_composer_page(page, event="migrated.upload_page_park_failed")
                self.assertEqual(park_calls, [])
                self.assertEqual(len(sleeps), 2, sleeps)
                self.assertTrue(3.5 <= sleeps[1] <= 7.5, sleeps)

                # 视频 I2V/R2V 独立调用 _upload_via_toolbar 也触发 3.5–7.5s 上传节拍
                await uframe._upload_via_toolbar(page, "proj1234", "frame01.png")
                self.assertEqual(len(sleeps), 3, sleeps)
                self.assertTrue(3.5 <= sleeps[2] <= 7.5, sleeps)

                # 灌词后等待 2.5–5.5s + 最小在场补齐（mock sleep 未推进真实时间，因此会补足 14–22s）
                await sub.send_prompt(page, "hello")
                self.assertEqual(len(sleeps), 5, sleeps)
                self.assertTrue(2.5 <= sleeps[3] <= 5.5, sleeps)
                self.assertTrue(13.5 <= sleeps[4] <= 22.0, sleeps)

                # 任务结束真实 park 后，再次进同项目页应重新触发 8.5–15.0s 冷却
                await sess._park_composer_page(page, event="post_job_park")
                self.assertEqual(park_calls, ["post_job_park"])
                await gate.ensure_editor(page, "proj1234")
                self.assertEqual(len(sleeps), 6, sleeps)
                self.assertTrue(8.5 <= sleeps[5] <= 15.0, sleeps)
                return sleeps

        asyncio.run(_exercise_pacing())

        # 2) 验证 rotate_warm_page 冷却期被取消时，关闭新页签并标 _unusable=True
        async def _exercise_cancel() -> None:
            old_page = _PlaywrightFakePage()
            new_page = _PlaywrightFakePage()
            queue: asyncio.Queue[Any] = asyncio.Queue()
            queue.put_nowait(old_page)
            transport = SimpleNamespace(_page=old_page, _generate_lock=asyncio.Lock(), _deferred_park_pending=False)
            gate = asyncio.Event()
            gate.set()
            client = SimpleNamespace(
                _context=SimpleNamespace(new_page=AsyncMock(return_value=new_page)),
                _page_queue=queue,
                _page=old_page,
                _pages=[old_page],
                transport=transport,
                _relaunch_gate=gate,
                _relaunch_lock=asyncio.Lock(),
                _unusable=False,
                settings=SimpleNamespace(concurrency=1),
            )
            with patch("asyncio.sleep", side_effect=asyncio.CancelledError()):
                with self.assertRaises(asyncio.CancelledError):
                    await guard.rotate_warm_page(client, reason="cancel_test")
            self.assertTrue(client._unusable)
            self.assertTrue(new_page.closed)

        asyncio.run(_exercise_cancel())



    def test_picker_recheck_is_local_bounded_and_keeps_exact_identity(self) -> None:
        import asyncio
        from types import SimpleNamespace

        class Mention:
            async def _mention_by_token(self, page, query, token, media_id, *, expect_chips):
                await page.evaluate("caret", "editor")
                choices = await page.evaluate("tokens", "picker")
                if token not in choices:
                    raise LookupError("reference missing")
                page.commit(choices.index(token), expect_chips)

        module = SimpleNamespace(MentionMixin=Mention, _OPTION_TOKENS_JS="tokens",
                                 ReferenceNotFoundError=LookupError,
                                 PICKER_OPTION="picker", log=mock.Mock())
        self.assertTrue(guard._install_reference_picker_recheck(module))
        first = Mention._mention_by_token
        self.assertTrue(guard._install_reference_picker_recheck(module))
        self.assertIs(first, Mention._mention_by_token)

        def scenario(*responses):
            page = SimpleNamespace(url="project/A", commit=mock.Mock(),
                                   wait_for_timeout=mock.AsyncMock(),
                                   evaluate=mock.AsyncMock(side_effect=[None, *responses]))
            return page, Mention()._mention_by_token(page, "caption", "target", "id", expect_chips=7)

        page, call = scenario(["target"])
        asyncio.run(call)
        page.wait_for_timeout.assert_not_awaited()
        page.commit.assert_called_once_with(0, 7)
        for initial in ([], [""], ["other"]):
            page, call = scenario(initial, ["other", "target"])
            asyncio.run(call)
            page.wait_for_timeout.assert_awaited_once_with(2500)
            page.commit.assert_called_once_with(1, 7)
            self.assertEqual(page.evaluate.await_count, 3)

        page, call = scenario(["wrong"], ["wrong"], ["target"])
        with self.assertRaises(LookupError):
            asyncio.run(call)
        page.commit.assert_not_called()
        page.wait_for_timeout.assert_awaited_once_with(2500)
        page, call = scenario([], ["target"])
        page.wait_for_timeout.side_effect = lambda _: setattr(page, "url", "project/B")
        with self.assertRaisesRegex(RuntimeError, "changed page"):
            asyncio.run(call)
        page.commit.assert_not_called()
        page, call = scenario(RuntimeError("blocked"))
        with self.assertRaisesRegex(RuntimeError, "blocked"):
            asyncio.run(call)
        page.wait_for_timeout.assert_not_awaited()

    def test_multi_ref_window_is_request_local_and_allows_only_one_reload(self) -> None:
        import asyncio
        from types import SimpleNamespace

        class Mention:
            async def reference_existing(self, page, project_id, request, *, name_resolver=None):
                return ("native",)

        sdk = SimpleNamespace(MentionMixin=Mention, ReferenceNotFoundError=LookupError,
                              _picker_query=mock.Mock(), _heal_catalog=mock.AsyncMock(),
                              refreshed_from_picker=mock.AsyncMock(return_value=None), log=mock.Mock())
        self.assertTrue(guard._install_multi_ref_window(sdk))
        first = Mention.reference_existing
        self.assertTrue(guard._install_multi_ref_window(sdk))
        self.assertIs(Mention.reference_existing, first)

        def miss():
            exc = LookupError("picker mismatch")
            exc._agy_picker_miss = True
            return exc

        def scenario(count, elapsed, outcomes, expected, reloads):
            page = SimpleNamespace(url="project/A", reload=mock.AsyncMock(),
                                   wait_for_timeout=mock.AsyncMock())
            refs = tuple(SimpleNamespace(name=str(i), display_name="x") for i in range(count))
            composer = Mention()
            composer.await_existing_references = mock.AsyncMock(return_value={})
            composer.apply_image_settings = mock.AsyncMock()
            composer.attach_existing_references = mock.AsyncMock(side_effect=outcomes)
            composer.ensure_editor = mock.AsyncMock(return_value="classic")
            clock = SimpleNamespace(monotonic=mock.Mock(side_effect=[0, elapsed, elapsed]))
            with mock.patch.object(guard, "time", clock):
                call = composer.reference_existing(page, "A", SimpleNamespace(refs=refs))
                if expected is None:
                    with self.assertRaises(LookupError):
                        asyncio.run(call)
                else:
                    self.assertEqual(asyncio.run(call), expected)
            self.assertEqual(page.reload.await_count, reloads)
            self.assertEqual(page.wait_for_timeout.await_count, reloads)
            if reloads:
                page.wait_for_timeout.assert_awaited_once_with(6500)
                composer.ensure_editor.assert_awaited_once_with(page, "A")

        ok = ("ok",)
        scenario(7, 71, [ok], ok, 0)
        scenario(7, 71, [miss(), ok], ok, 1)
        scenario(7, 90, [miss()], None, 0)
        scenario(14, 160, [miss(), ok], ok, 1)
        scenario(2, 23, [miss(), miss()], None, 1)
        scenario(2, 30, [miss()], None, 0)
        scenario(7, 23, [LookupError("unexpected chip")], None, 0)
        scenario(1, 0, [], ("native",), 0)


    def test_stale_grid_media_uuid_extraction_and_db_exclusion(self) -> None:
        """验证 exit=32 失效 UUID 提取、state 持久化与 load_gflow_db_project_media_map / apply_project_media_reuse 排除。"""
        import hashlib
        import sqlite3

        stale_uid = "00000000-0000-4000-8000-000000000005"
        fresh_uid = "00000000-0000-4000-8000-000000000006"
        proj = "00000000-0000-4000-8000-000000000004"

        err_text = (
            f"migrated host: image {stale_uid.upper()} is not in this project's grid, "
            "so it cannot be referenced in place"
        )
        extracted = runner.extract_stale_grid_media_ids(err_text, f"duplicate {err_text}")
        self.assertEqual(extracted, [stale_uid])

        state: dict[str, Any] = {}
        added = runner._record_stale_grid_media_ids(state, proj, extracted)
        self.assertEqual(added, [stale_uid])
        self.assertEqual(runner._record_stale_grid_media_ids(state, proj, extracted), [])
        self.assertEqual(runner._get_project_stale_media_ids(state, proj), {stale_uid})

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ref_img = td_path / "portrait.png"
            ref_bytes = b"fake-png-bytes-for-stale-exclusion"
            ref_img.write_bytes(ref_bytes)
            ref_sha = hashlib.sha256(ref_bytes).hexdigest()

            db_path = td_path / "gflow.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE assets (
                    id INTEGER PRIMARY KEY,
                    profile_name TEXT,
                    flow_project_id TEXT,
                    flow_media_id TEXT,
                    kind TEXT,
                    status TEXT,
                    metadata_json TEXT,
                    created_at TEXT
                );
                CREATE TABLE local_files (
                    id INTEGER PRIMARY KEY,
                    asset_id INTEGER,
                    profile_name TEXT,
                    path TEXT,
                    sha256 TEXT,
                    superseded_at TEXT,
                    created_at TEXT
                );
                """
            )
            conn.execute(
                "INSERT INTO assets VALUES (1, 'p1', ?, ?, 'image', 'ready', ?, '2026-12-07T09:16:00Z')",
                (proj, stale_uid, json.dumps({"display_name": "old_portrait.png"})),
            )
            conn.execute(
                "INSERT INTO local_files VALUES (1, 1, 'p1', ?, ?, NULL, '2026-12-07T09:16:00Z')",
                (str(ref_img.resolve()), ref_sha),
            )
            conn.commit()
            conn.close()

            # 1) 不排除时命中旧 UUID
            m_all = adapters.load_gflow_db_project_media_map(proj, db_path=db_path, profile="p1")
            self.assertEqual(m_all["sha256_map"].get(ref_sha), stale_uid)

            # 2) 排除 stale_uid 后 DB 返回空，apply_project_media_reuse 保留本地路径以便干净重传
            m_filtered = adapters.load_gflow_db_project_media_map(
                proj, db_path=db_path, profile="p1", exclude_media_ids={stale_uid},
            )
            self.assertEqual(m_filtered, {})
            jobs_in = [{"job_id": "j1", "refs": [str(ref_img.resolve())], "meta": {}}]
            jobs_out = adapters.apply_project_media_reuse(
                jobs_in, proj, db_path=db_path, profile="p1", exclude_media_ids={stale_uid},
            )
            self.assertEqual(jobs_out[0]["refs"], [str(ref_img.resolve())])

            # 3) 若 DB 中已有更新的同图有效 UUID，排除旧 UUID 后自动选新 UUID
            conn2 = sqlite3.connect(db_path)
            conn2.execute(
                "INSERT INTO assets VALUES (2, 'p1', ?, ?, 'image', 'ready', ?, '2026-12-07T15:10:00Z')",
                (proj, fresh_uid, json.dumps({"display_name": "fresh_portrait.png"})),
            )
            conn2.execute(
                "INSERT INTO local_files VALUES (2, 2, 'p1', ?, ?, NULL, '2026-12-07T15:10:00Z')",
                (str(ref_img.resolve()), ref_sha),
            )
            conn2.commit()
            conn2.close()
            jobs_out2 = adapters.apply_project_media_reuse(
                jobs_in, proj, db_path=db_path, profile="p1", exclude_media_ids={stale_uid},
            )
            self.assertEqual(jobs_out2[0]["refs"], [fresh_uid])




    def test_image_download_timeout_guard_upgrades_timeout_and_retries_only_cdn_timeout(self) -> None:
        """验证补丁 #7：生成后签名 CDN download_image 自动将 120s 超时提至 300s，且仅对 CDN 超时重试一次、绝不重试 WAF/4xx。"""
        import asyncio
        import contextlib
        import io
        import types

        observed_timeouts: list[float] = []
        sleeps: list[float] = []
        attempts = {"count": 0}

        class _FakeReqCtx:
            async def get(self, url: str, *, max_redirects: int = 2, timeout: float = 120_000) -> str:
                observed_timeouts.append(float(timeout))
                attempts["count"] += 1
                if attempts["count"] == 1:
                    raise TimeoutError("APIRequestContext.get: Timeout 120000ms exceeded.")
                return "ok-bytes"

        class _FakePage:
            def __init__(self) -> None:
                self.request = _FakeReqCtx()

        class _FakeWafErr(Exception):
            pass

        _FakeWafErr.__name__ = "WafRejectionError"

        class _FakeGenerationSurface:
            def __init__(self, page: Any) -> None:
                self._page = page

            async def download_image(self, image: Any, out_path: Any) -> Any:
                if getattr(image, "fail_waf", False):
                    attempts["count"] += 1
                    raise _FakeWafErr("403 WAF")
                await self._page.request.get(image.fife_url, max_redirects=2, timeout=120_000)
                return out_path

        mod_gen = types.ModuleType("gflow_cli.api._flow_generation")
        mod_gen.GenerationSurface = _FakeGenerationSurface  # type: ignore[attr-defined]
        fake_mods = {
            "gflow_cli": types.ModuleType("gflow_cli"),
            "gflow_cli.api": types.ModuleType("gflow_cli.api"),
            "gflow_cli.api._flow_generation": mod_gen,
        }
        fake_mods["gflow_cli.api"]._flow_generation = mod_gen  # type: ignore[attr-defined]

        async def _fast_sleep(sec: float) -> None:
            sleeps.append(float(sec))

        with mock.patch.dict(sys.modules, fake_mods, clear=False):
            r1 = guard.install_gflow_client_pacing()
            r2 = guard.install_gflow_client_pacing()
            self.assertTrue(r1.get("image_download_timeout_guard"))
            self.assertEqual(r2, r1)

            page = _FakePage()
            surf = _FakeGenerationSurface(page)
            img = types.SimpleNamespace(fife_url="https://flow-content.google/image/abc", media_name="mid-abc-1234", fail_waf=False)
            err_buf = io.StringIO()
            with mock.patch.object(guard.asyncio, "sleep", side_effect=_fast_sleep), \
                 contextlib.redirect_stderr(err_buf):
                res = asyncio.run(surf.download_image(img, Path("out_1.jpg")))
            self.assertEqual(res, Path("out_1.jpg"))
            self.assertEqual(observed_timeouts, [float(guard.FLOW_IMAGE_DOWNLOAD_TIMEOUT_MS), float(guard.FLOW_IMAGE_DOWNLOAD_TIMEOUT_MS)])
            self.assertEqual(len(sleeps), 1)
            self.assertIn("image_cdn_download_retry", err_buf.getvalue())

            # download_image 作用域外不篡改默认 timeout
            observed_timeouts.clear()
            asyncio.run(page.request.get("https://example.com/other", timeout=120_000))
            self.assertEqual(observed_timeouts, [120_000.0])

            # 非超时异常（WAF / 4xx）严格零重试
            attempts["count"] = 0
            waf_img = types.SimpleNamespace(fife_url="https://flow-content.google/image/waf", media_name="mid-waf", fail_waf=True)
            with self.assertRaises(_FakeWafErr):
                asyncio.run(surf.download_image(waf_img, Path("out_waf.jpg")))
            self.assertEqual(attempts["count"], 1)

    def test_worker_failure_preserves_created_project_id_and_partial_images(self) -> None:
        """验证首条任务建项目并部分落盘后因下载失败退出时，flow_project_id 与已落盘图片路径被完整持久化，避免续跑重复建项目。"""
        import asyncio
        import tempfile
        import types
        import flow_session_worker as worker

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "images"
            out_dir.mkdir(parents=True, exist_ok=True)
            saved_1 = out_dir / "JOB_01_1.jpg"

            class _FakeProject:
                def __init__(self, project_id: str, title: str = "") -> None:
                    self.project_id = project_id
                    self.title = title

            class _FakeEnum:
                def __init__(self, value: str) -> None:
                    self.value = value

                @classmethod
                def from_cli(cls, raw: str) -> "_FakeEnum":
                    return cls(raw)

            class _FakeReq:
                def __init__(self, **kw: Any) -> None:
                    self.refs = kw.get("refs", ())
                    self.ref_paths = kw.get("ref_paths", ())

            class _FakeClient:
                async def create_project(self, *, title: str) -> _FakeProject:
                    return _FakeProject("proj-created-197f19b8", title)

                async def generate_images_batch(self, *, project_id: str, req: Any, count: int, **kw: Any) -> list[Any]:
                    return [
                        types.SimpleNamespace(media_name="mid-1"),
                        types.SimpleNamespace(media_name="mid-2"),
                    ]

                async def download_image(self, img: Any, target: Path) -> Path:
                    if img.media_name == "mid-1":
                        target.write_bytes(b"fake-jpg")
                        return target
                    raise TimeoutError("APIRequestContext.get: Timeout 120000ms exceeded.")

            class _FakeRecorder:
                def verify_media_attribution(self, **kw: Any) -> None:
                    pass

            class _DummyErr(Exception):
                pass

            async def _resolve_and_apply(_client: Any, req: Any, **kw: Any) -> Any:
                return req

            rt = {
                "Model": _FakeEnum,
                "Aspect": _FakeEnum,
                "UiMode": _FakeEnum,
                "ImageRef": type("_ImgRef", (), {}),
                "_classify_ref": lambda r: Path(r),
                "_enrich_uuid_refs": lambda refs, prof, project_id="": list(refs),
                "ProjectInfo": _FakeProject,
                "GenerateImageRequest": _FakeReq,
                "resolve_and_apply": _resolve_and_apply,
                "wire_refresh_resolver": lambda *a, **kw: None,
                "numbered_path": lambda base, idx: base.with_name(f"{base.stem}_{idx}{base.suffix}"),
                "record_undownloaded_images_safe": lambda *a, **kw: ["mid-2"],
                "record_failed_operation_safe": lambda *a, **kw: None,
                "OperationKind": types.SimpleNamespace(I2I=_FakeEnum("i2i"), T2I=_FakeEnum("t2i")),
                "BrowserSessionClosedError": _DummyErr,
                "RelaunchFailed": _DummyErr,
                "ConfigurationError": _DummyErr,
                "GFlowError": _DummyErr,
                "exit_code_for": lambda _e: 1,
                "click": types.SimpleNamespace(ClickException=_DummyErr),
                "pre_submit_error_types": (),
                "logger": None,
                "structlog": None,
            }
            payload, dead = asyncio.run(
                worker._handle_generate(
                    {
                        "job_id": "JOB_01",
                        "mode": "t2i",
                        "prompt": "test prompt",
                        "model": "nano3",
                        "aspect": "16:9",
                        "count": 2,
                        "output_file": str(out_dir / "JOB_01.jpg"),
                        "profile": "demo_account_c",
                    },
                    client=_FakeClient(),
                    recorder=_FakeRecorder(),
                    profile_name="demo_account_c",
                    profile_dir=root / "prof",
                    default_out_dir=out_dir,
                    rt=rt,
                )
            )
            self.assertFalse(payload["ok"])
            self.assertFalse(dead)
            self.assertEqual(payload["project_id"], "proj-created-197f19b8")
            self.assertEqual(payload["media_ids"], ["mid-1", "mid-2"])
            self.assertEqual(payload["images"], [str(saved_1)])
            self.assertEqual(payload["undownloaded_media_ids"], ["mid-2"])

            # 同步验证 flow_image_runner.cmd_run 遇到此类 worker 失败时把 project_id 与 partial_images 持久化进 state
            work_dir = root / "work"
            work_dir.mkdir(parents=True, exist_ok=True)
            out_img = work_dir / "images" / "JOB_01.png"
            plan = {
                "ok": True,
                "version": 1,
                "project_id": "",
                "project_name": "test_proj",
                "sources": {"explicit_profile": "demo_account_c"},
                "jobs": [
                    {
                        "job_id": "JOB_01",
                        "wave_id": 1,
                        "model": "nano3",
                        "aspect": "16:9",
                        "count": 2,
                        "prompt": "clean prompt",
                        "refs": [],
                        "out_file": str(out_img),
                        "meta": {},
                    }
                ],
            }
            guard.atomic_write_json(work_dir / "flow_image_plan.json", plan)
            ledger_p = root / "ledger.json"

            class _FakeWorkerClient:
                is_daemon = True
                already_running = True
                calls_sent = 0
                pid = 99999
                token = "tok"
                chrome_launch_id = "launch-1"
                state_path = root / "daemon.json"

                def generate(self, _gen_payload: dict[str, Any], timeout: int = 600) -> dict[str, Any]:
                    return {
                        "ok": False,
                        "exit_code": 1,
                        "profile": "demo_account_c",
                        "project_id": "proj-created-197f19b8",
                        "media_id": "mid-1",
                        "media_ids": ["mid-1", "mid-2"],
                        "images": [str(saved_1)],
                        "undownloaded_media_ids": ["mid-2"],
                        "request_sent": True,
                        "stderr": "APIRequestContext.get: Timeout 120000ms exceeded.",
                    }

                def close(self, force_stop: bool = False) -> dict[str, Any]:
                    return {"ok": True, "stopped": True}

            args = runner.build_parser().parse_args([
                "run",
                "--work-dir", str(work_dir),
                "--ledger-path", str(ledger_p),
                "--profile", "demo_account_c",
                "--session-mode", "daemon",
                "--no-sleep",
                "--timeout", "600",
            ])
            with mock.patch.object(runner, "find_gflow_bin", return_value="gflow"), \
                 mock.patch.object(runner, "_image_session_mode", return_value="daemon"), \
                 mock.patch.object(runner, "_job_daemon_probe", return_value={"alive": True}), \
                 mock.patch.object(runner, "_start_image_session", return_value=_FakeWorkerClient()), \
                 mock.patch.object(runner, "resolve_flow_runtime_env", return_value=({}, {"requested": "ui_automation", "reason": "test"})):
                rc = runner.cmd_run(args)
            self.assertNotEqual(rc, 0)
            st = json.loads((work_dir / "flow_image_state.json").read_text(encoding="utf-8"))
            self.assertEqual(st["flow_project_id"], "proj-created-197f19b8")
            self.assertEqual(st["jobs"]["JOB_01"]["media_ids"], ["mid-1", "mid-2"])
            self.assertEqual(st["jobs"]["JOB_01"]["partial_images"], [str(saved_1)])
            self.assertEqual(st["jobs"]["JOB_01"]["undownloaded_media_ids"], ["mid-2"])

    def test_cross_pack_and_cross_wave_rest_guard_normal_and_recovery(self) -> None:
        """跨包/跨目录或跨进程切波必须强守波间冷却（日常 4-6m / 恢复期 8-10m），同包同波不受影响。"""
        with tempfile.TemporaryDirectory() as td:
            ledger_p = Path(td) / "ledger.json"
            gov = guard.TrafficGovernor(ledger_p)
            policy = guard.TrafficPolicy()
            base_ts = 1_800_000_000.0

            # 1) 日常态：上包 _flow_w3_p03_work 刚结束 56s 后切 _flow_w3_p04_work -> 强制补足 240s 下限（随机 240-360s）
            gov.save({
                "events": [{
                    "ts": base_ts,
                    "submit_start_ts": base_ts - 40.0,
                    "action": "image_i2i",
                    "episode": "_flow_w3_p03_work",
                    "segment": "segment_17",
                    "wave_id": 1,
                    "outcome": "OK",
                    "exit_code": 0,
                    "recaptcha_tokens": 1,
                    "submit_tokens": 1,
                    "quota_units": 4,
                    "model": "nano3",
                    "quota_pool": "nano3_1k",
                }],
                "breaker": {},
            })
            ok, wait_s, _, rc, s = gov.check_image_pre_submit(
                "image_i2i", "nano3", policy, count=4, has_uploads=True,
                current_ts=base_ts + 56.0, episode="_flow_w3_p04_work", wave_id=1,
            )
            self.assertTrue(ok)
            self.assertEqual(rc, guard.EXIT_OK)
            self.assertTrue(s["pack_switch_detected"])
            self.assertEqual(s["pack_switch_kind"], "episode")
            self.assertAlmostEqual(s["pack_switch_wait_sec"], 184.0, delta=0.5)
            self.assertGreaterEqual(wait_s, 183.5)
            sleep_s = runner._calc_gap_sleep(s, wait_s, is_first_in_run=True, now_ts=base_ts + 56.0, has_uploads=True)
            self.assertGreaterEqual(sleep_s, 183.5)
            self.assertLessEqual(sleep_s, 305.0)

            # 2) 同包同波（_flow_w3_p03_work, wave 1）续跑 -> 不触发跨包冷却
            ok_same, wait_same, _, _, s_same = gov.check_image_pre_submit(
                "image_i2i", "nano3", policy, count=4, has_uploads=False,
                current_ts=base_ts + 56.0, episode="_flow_w3_p03_work", wave_id=1,
            )
            self.assertTrue(ok_same)
            self.assertFalse(s_same["pack_switch_detected"])
            self.assertEqual(s_same["pack_switch_wait_sec"], 0.0)
            self.assertLess(wait_same, 30.0)

            # 3) 同包跨进程切波（_flow_w3_p03_work, wave 1 -> wave 2）-> 触发波间冷却
            ok_wave, wait_wave, _, _, s_wave = gov.check_image_pre_submit(
                "image_i2i", "nano3", policy, count=4, has_uploads=False,
                current_ts=base_ts + 56.0, episode="_flow_w3_p03_work", wave_id=2,
            )
            self.assertTrue(ok_wave)
            self.assertTrue(s_wave["pack_switch_detected"])
            self.assertEqual(s_wave["pack_switch_kind"], "wave")
            self.assertAlmostEqual(wait_wave, 184.0, delta=0.5)

            # 4) WAF 恢复未毕业期：跨包切 _flow_w3_p04_work 仅隔 56s -> 强制补足 480s 下限（随机 480-600s）
            gov.save({
                "events": [
                    {
                        "ts": base_ts - 3600.0,
                        "submit_start_ts": base_ts - 3650.0,
                        "action": "image_i2i",
                        "episode": "_flow_w3_p03_work",
                        "segment": "segment_13",
                        "outcome": "WAF_403",
                        "exit_code": 10,
                        "is_waf": True,
                        "recaptcha_tokens": 1,
                        "submit_tokens": 1,
                    },
                    {
                        "ts": base_ts - 600.0,
                        "submit_start_ts": base_ts - 640.0,
                        "action": "image_i2i",
                        "episode": "_flow_w3_p03_work",
                        "segment": "segment_14",
                        "wave_id": 1,
                        "outcome": "OK",
                        "exit_code": 0,
                        "recaptcha_tokens": 1,
                        "submit_tokens": 1,
                        "quota_units": 4,
                        "model": "nano3",
                        "quota_pool": "nano3_1k",
                    },
                    {
                        "ts": base_ts,
                        "submit_start_ts": base_ts - 40.0,
                        "action": "image_i2i",
                        "episode": "_flow_w3_p03_work",
                        "segment": "segment_17",
                        "wave_id": 1,
                        "outcome": "OK",
                        "exit_code": 0,
                        "recaptcha_tokens": 1,
                        "submit_tokens": 1,
                        "quota_units": 4,
                        "model": "nano3",
                        "quota_pool": "nano3_1k",
                    },
                ],
                "breaker": {},
            })
            ok_rec, wait_rec, _, _, s_rec = gov.check_image_pre_submit(
                "image_i2i", "nano3", policy, count=4, has_uploads=True,
                current_ts=base_ts + 56.0, episode="_flow_w3_p04_work", wave_id=1,
            )
            self.assertTrue(ok_rec)
            self.assertTrue(s_rec["recent_waf_recovery"])
            self.assertTrue(s_rec["pack_switch_detected"])
            self.assertAlmostEqual(s_rec["pack_switch_wait_sec"], 424.0, delta=0.5)
            self.assertGreaterEqual(wait_rec, 423.5)
            sleep_rec = runner._calc_gap_sleep(s_rec, wait_rec, is_first_in_run=True, now_ts=base_ts + 56.0, has_uploads=True)
            self.assertGreaterEqual(sleep_rec, 423.5)
            self.assertLessEqual(sleep_rec, 545.0)

            # 5) 恢复期已等满 610s -> pack_switch_wait_sec 归零
            ok_done, wait_done, _, _, s_done = gov.check_image_pre_submit(
                "image_i2i", "nano3", policy, count=4, has_uploads=False,
                current_ts=base_ts + 610.0, episode="_flow_w3_p04_work", wave_id=1,
            )
            self.assertTrue(ok_done)
            self.assertEqual(s_done["pack_switch_wait_sec"], 0.0)
            self.assertEqual(wait_done, 0.0)



    def test_new_project_heat_aware_rest_only_on_high_heat_new_project(self) -> None:
        """建新项目前按热度条件触发 12-18m 大休：低热/复用旧项目/已自然排空/记录大休后均为 0 等待。"""
        from unittest import mock
        from flow_traffic_guard import TrafficGovernor, TrafficPolicy
        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "ledger.json"
            gov = TrafficGovernor(ledger, profile="demo_account_d")
            policy = TrafficPolicy()
            base_ts = 1_800_000_000.0

            def _add_ev(i: int) -> None:
                ev_ts = base_ts + i * 90.0
                with mock.patch("flow_traffic_guard.now_ts", return_value=ev_ts):
                    gov.record_event(
                        action="image_i2i",
                        episode="_pack_a",
                        segment=f"j_{i}",
                        credits=0.0,
                        outcome="ok",
                        exit_code=0,
                        model="nano3",
                        quota_pool="nano3_1k",
                        recaptcha_tokens=1,
                        upload_tokens=1,
                        wave_id=1,
                    )

            # 1) 低热态（仅 4 次提交）新建项目 -> 不触发热度大休
            for i in range(4):
                _add_ev(i)
            ok_low, _, _, _, s_low = gov.check_image_pre_submit(
                "image_i2i", "nano3", policy,
                current_ts=base_ts + 4 * 90.0 + 300.0,
                episode="_pack_b", wave_id=1, creating_new_project=True,
            )
            self.assertTrue(ok_low)
            self.assertFalse(s_low["new_project_heat_high"])
            self.assertFalse(s_low["new_project_heat_rest_due"])
            self.assertEqual(s_low["new_project_heat_rest_wait_sec"], 0.0)

            # 2) 高热态（近 90m 达 12 次提交）：复用旧项目不触发，新建项目触发 12-18m
            for i in range(4, 12):
                _add_ev(i)
            last_ev_ts = base_ts + 11 * 90.0
            check_ts = last_ev_ts + 300.0  # 距上一镜仅 5 分钟

            # 2a) 复用旧项目 -> 0 热度大休
            ok_reuse, _, _, _, s_reuse = gov.check_image_pre_submit(
                "image_i2i", "nano3", policy,
                current_ts=check_ts,
                episode="_pack_a", wave_id=1, creating_new_project=False,
            )
            self.assertTrue(ok_reuse)
            self.assertTrue(s_reuse["new_project_heat_high"])
            self.assertFalse(s_reuse["new_project_heat_rest_due"])

            # 2b) 新建项目 -> 触发 12-18m 热度大休（已过 5m，剩余下限 7m = 420s）
            ok_new, wait_new, _, _, s_new = gov.check_image_pre_submit(
                "image_i2i", "nano3", policy,
                current_ts=check_ts,
                episode="_pack_b", wave_id=1, creating_new_project=True,
            )
            self.assertTrue(ok_new)
            self.assertTrue(s_new["new_project_heat_rest_due"])
            self.assertAlmostEqual(s_new["new_project_heat_rest_wait_sec"], 420.0, delta=0.5)
            self.assertGreaterEqual(wait_new, 420.0)

            # 2c) 若已自然静置超过 18m (1080s)，不再触发等待
            ok_drained, _, _, _, s_drained = gov.check_image_pre_submit(
                "image_i2i", "nano3", policy,
                current_ts=last_ev_ts + 1100.0,
                episode="_pack_b", wave_id=1, creating_new_project=True,
            )
            self.assertTrue(ok_drained)
            self.assertFalse(s_drained["new_project_heat_rest_due"])

            # 2d) 记录 record_heat_rest() 后高热清零
            gov.record_heat_rest(current_ts=check_ts + 420.0)
            ok_after, _, _, _, s_after = gov.check_image_pre_submit(
                "image_i2i", "nano3", policy,
                current_ts=check_ts + 425.0,
                episode="_pack_b", wave_id=1, creating_new_project=True,
            )
            self.assertTrue(ok_after)
            self.assertFalse(s_after["new_project_heat_high"])
            self.assertFalse(s_after["new_project_heat_rest_due"])


if __name__ == "__main__":
    unittest.main()
