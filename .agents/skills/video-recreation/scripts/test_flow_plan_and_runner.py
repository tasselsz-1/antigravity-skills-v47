#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
V4.7 Google Flow 投喂规划器与第三棒打包回归测试套件 (test_flow_plan_and_runner.py)
覆盖：
1. Bug 1: segment / segment_id / id 键名兼容 + cuts.csv 多镜头段确定性聚合
2. Bug 2: r2v / Ingredients 多图参考提取、Handles 死律 A、上限与占位符/缺文件硬拦截、--use-characters 配对绑定
3. Bug 3: cloud_pipeline.py phase3-pack 杜绝 '角色01_角色名_初始_肖像.png' 占位符、8s Frames 不误判、英文名/cuts摘要匹配
4. Bug 4: extract_and_sanitize_flow_prompt 剥离中文元数据与 ```json video_assets```，完整保留英文正文
5. E2E: flow_runner.py plan + run --dry-run（零联网、零积分）
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from flow_plan_builder import (  # noqa: E402
    _enforce_realtime_pacing,
    build_flow_plan,
    extract_and_sanitize_flow_prompt,
    load_cuts_csv,
)
from flow_runner import (  # noqa: E402
    _extract_character_entity_id,
    _extract_credits_remaining,
    _extract_media_meta,
    _extract_project_id,
    _parse_json_stdout,
    cmd_setup_characters,
)
from flow_traffic_guard import classify_gflow_failure  # noqa: E402

FLOW_RUNNER = SCRIPT_DIR / "flow_runner.py"
CLOUD_PIPELINE = SCRIPT_DIR / "cloud_pipeline.py"


def _touch_png(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Minimal valid PNG header + non-empty bytes
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    return path


def _make_raw_body(en_prompt: str, ing_refs: list[str] | None = None, shots: int = 1) -> str:
    shot_lines = "\n".join(
        f"- 镜头{i:02d}：对应首帧 `segment_01_镜头{i:02d}_首帧.png`" for i in range(1, shots + 1)
    )
    assets = {
        "video_assets": {
            "start_frame": "segment_01_镜头01_首帧.png",
            "end_frame": None,
            "ingredient_refs": ing_refs or [],
            "audio_refs": [],
            "note": "含 Handles 余量，禁尾帧",
        }
    }
    return (
        "- **时间区间**：`0.000s - 5.000s`（原时长 `5.00s`，生成时长 `6s`，Handles `1.00s`）\n"
        f"{shot_lines}\n\n"
        "```json\n"
        f"{json.dumps(assets, ensure_ascii=False, indent=2)}\n"
        "```\n\n"
        "### English 7-Element Closed-Lip Prompt (Google Flow)\n\n"
        f"{en_prompt}\n"
    )


class TestFlowPlanBuilderAndPack(unittest.TestCase):
    def setUp(self) -> None:
        self._lock_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._lock_tmp.cleanup)
        lock_patch = patch(
            "flow_plan_builder.DEFAULT_GLOBAL_LOCK_PATH",
            Path(self._lock_tmp.name) / "test_single_flight.lock",
        )
        lock_patch.start()
        self.addCleanup(lock_patch.stop)
    def test_bug1_cuts_csv_multi_shot_deterministic_aggregation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cuts = Path(td) / "cuts.csv"
            cuts.write_text(
                "segment,shot,start_sec,end_sec,duration_sec,gen_duration_sec,model_route,video_mode,need_tail_frame,scene\n"
                "segment_02,镜头01,4.920,9.840,4.920,8,Veo 3.1 Lite,Frames,False,SC01\n"
                "segment_02,镜头02,9.840,12.840,3.000,8,Veo 3.1 Lite,Frames,False,SC01\n"
                # 故意让后行路由/模式降级，验证聚合优先级不会用后行 Frames/Veo 覆盖前行 Ingredients/Omni 1.2
                "segment_57,镜头01,235.840,239.240,3.400,6,Omni Flash 1.2,Ingredients,False,SC07\n"
                "segment_57,镜头02,239.240,240.520,1.280,4,Veo 3.1 Lite,Frames,False,SC07\n",
                encoding="utf-8-sig",
            )
            cmap = load_cuts_csv(cuts)
            self.assertIn("segment_02", cmap)
            self.assertEqual(cmap["segment_02"]["shot_count"], "2")
            self.assertAlmostEqual(float(cmap["segment_02"]["actual_duration_sec"]), 7.92, places=2)
            self.assertAlmostEqual(float(cmap["segment_02"]["handles_trim_sec"]), 0.08, places=2)

            self.assertIn("segment_57", cmap)
            self.assertEqual(cmap["segment_57"]["shot_count"], "2")
            self.assertAlmostEqual(float(cmap["segment_57"]["actual_duration_sec"]), 4.68, places=2)
            self.assertEqual(cmap["segment_57"]["gen_duration_sec"], "6")
            self.assertEqual(cmap["segment_57"]["video_mode"], "Ingredients")
            self.assertEqual(cmap["segment_57"]["model_route"], "Omni Flash 1.2")
            self.assertAlmostEqual(float(cmap["segment_57"]["handles_trim_sec"]), 1.32, places=2)

    def test_bug1_segment_key_compat_and_duplicate_reject(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wk = root / "中间文件" / "在制工作区" / "第01集"
            wk.mkdir(parents=True, exist_ok=True)
            f1 = _touch_png(root / "分集" / "第01集" / "首尾及关键帧" / "segment_01_镜头01_首帧.png")
            f2 = _touch_png(root / "分集" / "第01集" / "首尾及关键帧" / "segment_02_镜头01_首帧.png")
            f3 = _touch_png(root / "分集" / "第01集" / "首尾及关键帧" / "segment_03_镜头01_首帧.png")
            en = "[1. Subject & Identity] Calm street in 1937. [7. Audio & SFX & Constraints] [Silent Emotional Acting — Lips Naturally Closed, No Spoken Dialogue, Pure Environment SFX Only] SFX: wind."
            manifest = {
                "episode": "第01集",
                "aspect_ratio": "9:16",
                "segments": [
                    {"segment": "segment_01", "model_route": "Veo 3.1 Lite", "video_mode": "Frames", "gen_duration_sec": 6, "duration_sec": 5.0, "first_frame_path": str(f1), "raw_body": _make_raw_body(en)},
                    {"segment_id": "segment_02", "model_route": "Veo 3.1 Lite", "video_mode": "Frames", "gen_duration_sec": 4, "duration_sec": 3.0, "first_frame_path": str(f2), "raw_body": _make_raw_body(en)},
                    {"id": "segment_03", "model_route": "Omni Flash 1.2", "video_mode": "Frames", "gen_duration_sec": 10, "duration_sec": 8.5, "first_frame_path": str(f3), "raw_body": _make_raw_body(en)},
                ],
            }
            (wk / "第三棒_视频推流投喂总表.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            plan = build_flow_plan(root, "第01集", batch_size=3, as_of_date="2026-11-25")
            self.assertTrue(plan["ok"], plan["errors"])
            self.assertEqual([j["segment_id"] for j in plan["jobs"]], ["segment_01", "segment_02", "segment_03"])
            self.assertEqual(len({j["out_file"] for j in plan["jobs"]}), 3)

            # 重复 segment_id 必须硬报错
            manifest["segments"].append(dict(manifest["segments"][0]))
            (wk / "第三棒_视频推流投喂总表.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            plan_dup = build_flow_plan(root, "第01集", batch_size=3, as_of_date="2026-11-25")
            self.assertFalse(plan_dup["ok"])
            self.assertTrue(any("重复" in e for e in plan_dup["errors"]))

    def test_bug2_r2v_refs_handles_law_placeholder_and_use_characters(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wk = root / "中间文件" / "在制工作区" / "第01集"
            wk.mkdir(parents=True, exist_ok=True)
            kf = root / "分集" / "第01集" / "首尾及关键帧"
            ch = root / "分集" / "第01集" / "人物"
            s65_1 = _touch_png(kf / "segment_65_镜头01_首帧.png")
            s65_2 = _touch_png(kf / "segment_65_镜头02_首帧.png")
            s65_tail = _touch_png(kf / "segment_65_镜头02_尾帧.png")
            yhm_p = _touch_png(ch / "杨惠敏_肖像.png")
            yhm_b = _touch_png(ch / "杨惠敏_主体.png")
            kid_p = _touch_png(ch / "闸北难民孩童_肖像.png")
            en = "[1. Subject & Identity] Yang Huimin turns on the smoky bank. [7. Audio & SFX & Constraints] [Silent Emotional Acting — Lips Naturally Closed, No Spoken Dialogue, Pure Environment SFX Only]"

            # 正常 r2v：含 Handles 余量 (0.16s > 0.15s)，即使误放尾帧也遵循 Handles 死律 A 剔除；同时 Veo 保持 <=3 张
            manifest = {
                "episode": "第01集",
                "aspect_ratio": "9:16",
                "segments": [
                    {
                        "segment": "segment_65",
                        "model_route": "Veo 3.1 Lite",
                        "video_mode": "Ingredients",
                        "gen_duration_sec": 8,
                        "duration_sec": 7.84,
                        "handles_trim_sec": 0.16,
                        "need_tail_frame": False,
                        "first_frame_path": str(s65_1),
                        "last_frame_path": str(s65_tail),
                        "matched_character_refs": [str(yhm_p), str(yhm_b)],
                        "multimodal_ingredients_list": [str(s65_1), str(s65_2), str(s65_tail), str(yhm_p)],
                        "raw_body": _make_raw_body(en, shots=2),
                    },
                    {
                        "segment": "segment_79",
                        "model_route": "Omni Flash 1.2",
                        "video_mode": "Ingredients",
                        "gen_duration_sec": 6,
                        "duration_sec": 5.04,
                        "handles_trim_sec": 0.96,
                        "need_tail_frame": False,
                        "first_frame_path": str(s65_1),
                        "last_frame_path": "EXEMPTED_NO_TAIL_FRAME_NEEDED",
                        "matched_character_refs": [str(yhm_p), str(yhm_b), str(kid_p)],
                        "multimodal_ingredients_list": [str(s65_1), str(yhm_p)],
                        "raw_body": _make_raw_body(en),
                    },
                ],
            }
            (wk / "第三棒_视频推流投喂总表.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            plan = build_flow_plan(root, "第01集", batch_size=3, as_of_date="2026-11-25")
            self.assertTrue(plan["ok"], plan["errors"])
            j65 = plan["jobs"][0]
            self.assertEqual(j65["subcmd"], "r2v")
            self.assertFalse(j65["tail_frame_attached"])
            self.assertEqual(j65["ref_count"], 3)
            self.assertNotIn("-e", j65["gflow_args"])
            self.assertNotIn(str(s65_tail.resolve()), j65["gflow_args"])
            # Omni 段自动补齐第二位出场主角 闸北难民孩童_肖像.png（3 <= 7）
            j79 = plan["jobs"][1]
            self.assertEqual(j79["ref_count"], 3)
            self.assertIn(str(kid_p.resolve()), j79["gflow_args"])

            # --use-characters 模式：已建档角色本地图被替换为 --reference-entity + --reference-entity-name 且保留 >=1 本地 --ref
            (wk / "flow_run_state.json").write_text(json.dumps({
                "version": 1,
                "flow_project_id": "proj-123",
                "characters": {
                    "杨惠敏": {
                        "entity_id": "ent-yhm-001",
                        "role_name": "杨惠敏",
                        "local_files": [str(yhm_p), str(yhm_b)],
                    }
                },
                "segments": {},
            }, ensure_ascii=False), encoding="utf-8")
            plan_uc = build_flow_plan(root, "第01集", batch_size=3, as_of_date="2026-11-25", use_characters=True)
            self.assertTrue(plan_uc["ok"], plan_uc["errors"])
            j65_uc = plan_uc["jobs"][0]
            self.assertEqual(j65_uc["ref_count"], 2)  # s65_1 + s65_2
            self.assertEqual(j65_uc["character_entities"], [{"id": "ent-yhm-001", "name": "杨惠敏"}])
            self.assertIn("--reference-entity", j65_uc["gflow_args"])
            self.assertIn("ent-yhm-001", j65_uc["gflow_args"])
            self.assertIn("--reference-entity-name", j65_uc["gflow_args"])
            self.assertIn("杨惠敏", j65_uc["gflow_args"])

            # 占位符路径必须硬报错而非静默丢弃
            manifest["segments"][0]["multimodal_ingredients_list"] = [
                str(s65_1), str(s65_2), "分集/第01集/人物/角色01_角色名_初始_肖像.png"
            ]
            (wk / "第三棒_视频推流投喂总表.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            plan_ph = build_flow_plan(root, "第01集", batch_size=3, as_of_date="2026-11-25")
            self.assertFalse(plan_ph["ok"])
            self.assertTrue(any("占位符" in e for e in plan_ph["errors"]))

            # 不存在的本地参考图必须硬报错
            manifest["segments"][0]["multimodal_ingredients_list"] = [
                str(s65_1), "分集/第01集/人物/不存在的角色.png"
            ]
            (wk / "第三棒_视频推流投喂总表.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            plan_miss = build_flow_plan(root, "第01集", batch_size=3, as_of_date="2026-11-25")
            self.assertFalse(plan_miss["ok"])
            self.assertTrue(any("不存在" in e for e in plan_miss["errors"]))

    def test_bug4_prompt_sanitization_strips_zh_meta_and_json(self) -> None:
        en = (
            "[1. Subject & Identity] 22-year-old female scout Yang Huimin stands by timber logs. "
            "[2. Action & Motion] She turns decisively forward; she speaks in clear Mandarin Chinese: \"Go now!\". "
            "[3. Camera & Composition] 9:16 vertical, 35mm lens. "
            "[7. Audio & SFX & Constraints] SFX: wind and footsteps. No watermark."
        )
        raw = _make_raw_body(en, ing_refs=["分集/第01集/人物/杨惠敏_肖像.png"], shots=2)
        cleaned, errs = extract_and_sanitize_flow_prompt(raw)
        self.assertEqual(errs, [])
        self.assertTrue(cleaned.startswith("[1. Subject & Identity]"))
        self.assertNotIn("```", cleaned)
        self.assertNotIn("video_assets", cleaned)
        self.assertNotIn("时间区间", cleaned)
        self.assertNotIn("镜头01", cleaned)
        self.assertIn("[Silent Emotional Acting — Lips Naturally Closed, No Spoken Dialogue, Pure Environment SFX Only]", cleaned)
        self.assertIn("[3. Camera & Composition] 9:16 vertical, 35mm lens.", cleaned)
        self.assertTrue(cleaned.endswith("No watermark."))

    def test_bug3_cloud_pipeline_phase3_pack_zero_placeholders(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ep_dir = root / "分集" / "第01集"
            wk = root / "中间文件" / "在制工作区" / "第01集"
            an = root / "中间文件" / "原片分析" / "第01集"
            for d in (ep_dir / "人物", ep_dir / "首尾及关键帧", ep_dir / "台词音频", ep_dir / "声线", wk, an):
                d.mkdir(parents=True, exist_ok=True)
            _touch_png(ep_dir / "人物" / "杨惠敏_肖像.png")
            _touch_png(ep_dir / "人物" / "杨惠敏_主体.png")
            _touch_png(ep_dir / "人物" / "孙元良_肖像.png")
            _touch_png(ep_dir / "人物" / "孙元良_主体.png")
            _touch_png(ep_dir / "人物" / "谢晋元_肖像.png")
            _touch_png(ep_dir / "人物" / "谢晋元_主体.png")
            _touch_png(ep_dir / "首尾及关键帧" / "segment_02_镜头01_首帧.png")
            _touch_png(ep_dir / "首尾及关键帧" / "segment_02_镜头02_首帧.png")
            _touch_png(ep_dir / "首尾及关键帧" / "segment_07_镜头01_首帧.png")
            _touch_png(ep_dir / "首尾及关键帧" / "segment_65_镜头01_首帧.png")
            _touch_png(ep_dir / "首尾及关键帧" / "segment_65_镜头02_首帧.png")
            _touch_png(ep_dir / "首尾及关键帧" / "segment_87_镜头01_首帧.png")
            (ep_dir / "第01集_台词生成表.csv").write_text("分段与镜号,说话角色,台词类型,起止时间轴与目标时长,绑定声线母本,CosyVoice2_情绪导演指令,视频通道与口型策略,输出音频文件名,台词正文\n", encoding="utf-8-sig")
            (ep_dir / "第01集_台词生成表.xlsx").write_bytes(b"PK_DUMMY")
            (wk / "style_and_cast.json").write_text(json.dumps({
                "aspect_ratio": "9:16",
                "characters": [
                    {"char_id": "CH_YANG_HUIMIN", "name": "杨惠敏", "english_anchor": "22-year-old scout Yang Huimin"},
                    {"char_id": "CH_XIE_JINYUAN", "name": "谢晋元", "english_anchor": "32-year-old Colonel Xie Jinyuan"},
                    {"char_id": "CH_SUN_YUANLIANG", "name": "孙元良", "english_anchor": "34-year-old General Sun Yuanliang"},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            (an / "cuts.csv").write_text(
                "segment,shot,start_sec,end_sec,duration_sec,gen_duration_sec,model_route,video_mode,need_tail_frame,scene,summary\n"
                "segment_02,镜头01,0.000,4.920,4.920,8,Veo 3.1 Lite,Frames,False,SC01,战前上海屋顶全景\n"
                "segment_02,镜头02,4.920,7.920,3.000,8,Veo 3.1 Lite,Frames,False,SC01,苏州河大桥全景\n"
                "segment_07,镜头01,7.920,16.920,9.000,10,Omni Flash 1.2,Frames,False,SC02,空镜广场远景\n"
                "segment_65,镜头01,16.920,22.520,5.600,8,Veo 3.1 Lite,Ingredients,False,SC07,大桥轰炸水柱\n"
                "segment_65,镜头02,22.520,24.760,2.240,8,Veo 3.1 Lite,Ingredients,False,SC07,杨惠敏转身呼喊\n"
                "segment_87,镜头01,24.760,32.000,7.240,8,Veo 3.1 Lite,Ingredients,False,SC09,指挥部大厅谢晋元与孙元良商议军情\n",
                encoding="utf-8-sig",
            )
            en_empty = "[1. Subject & Identity] Empty rooftops in 1937. [7. Audio & SFX & Constraints] [Silent Emotional Acting — Lips Naturally Closed, No Spoken Dialogue, Pure Environment SFX Only]"
            en_65 = "[1. Subject & Identity] Shot 2 cuts to 22-year-old female scout Yang Huimin by timber logs. [7. Audio & SFX & Constraints] [Silent Emotional Acting — Lips Naturally Closed, No Spoken Dialogue, Pure Environment SFX Only]"
            en_87 = "[1. Subject & Identity] Officers walk into the headquarters hall. [7. Audio & SFX & Constraints] [Silent Emotional Acting — Lips Naturally Closed, No Spoken Dialogue, Pure Environment SFX Only]"
            md_txt = (
                "# 第01集 视频提示词\n\n"
                "## segment_02 ｜ Veo 3.1 Lite | Frames | 8s\n"
                + _make_raw_body(en_empty, shots=2) + "\n"
                "## segment_07 ｜ Omni Flash 1.2 | Frames | 10s\n"
                + _make_raw_body(en_empty, shots=1) + "\n"
                "## segment_65 ｜ Veo 3.1 Lite | Ingredients | 8s\n"
                + _make_raw_body(en_65, shots=2) + "\n"
                "## segment_87 ｜ Veo 3.1 Lite | Ingredients | 8s\n"
                + _make_raw_body(en_87, ing_refs=["分集/第01集/人物/谢晋元_主体.png"], shots=1) + "\n"
            )
            (ep_dir / "第01集_视频提示词.md").write_text(md_txt, encoding="utf-8")

            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            res = subprocess.run(
                [sys.executable, str(CLOUD_PIPELINE), "phase3-pack", "--project-root", str(root), "--episode", "第01集"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=60,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

            manifest_txt = (wk / "第三棒_视频推流投喂总表.json").read_text(encoding="utf-8")
            handbook_txt = (ep_dir / "第01集_多模态视频推流投喂手册.md").read_text(encoding="utf-8")
            self.assertNotIn("角色01_角色名", manifest_txt)
            self.assertNotIn("角色01_角色名", handbook_txt)

            m = json.loads(manifest_txt)
            s_map = {s["segment"]: s for s in m["segments"]}
            # segment_02 (8s Frames) 不应误判为 Ingredients
            self.assertIn("Frames模式", s_map["segment_02"]["input_paradigm"])
            self.assertEqual(s_map["segment_02"]["shot_count"], 2)
            # segment_07 (Omni Frames) 不挂假角色卡
            self.assertIn("Frames", s_map["segment_07"]["input_paradigm"])
            self.assertEqual(len(s_map["segment_07"]["multimodal_ingredients_list"]), 1)
            # segment_65 精准匹配杨惠敏，共 3 张图 (<=3)
            self.assertTrue(any("杨惠敏_肖像.png" in p for p in s_map["segment_65"]["multimodal_ingredients_list"]))
            self.assertEqual(len(s_map["segment_65"]["multimodal_ingredients_list"]), 3)
            # segment_87 必须优先保留 video_assets.ingredient_refs 钦定的 谢晋元_主体.png（不被拼音靠前的孙元良挤掉）
            self.assertTrue(any("谢晋元_主体.png" in p for p in s_map["segment_87"]["multimodal_ingredients_list"]))
            self.assertEqual(len(s_map["segment_87"]["multimodal_ingredients_list"]), 3)
            # 总积分与 flow_plan_builder 口径一致：3*10 + 1*20 = 50.0
            self.assertEqual(m["estimated_total_flow_credits"], 50.0)

            # E2E: flow_runner.py plan + run --dry-run
            r_plan = subprocess.run(
                [sys.executable, str(FLOW_RUNNER), "plan", "--project-root", str(root), "--episode", "第01集", "--batch-size", "3", "--as-of-date", "2026-11-25"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=60,
            )
            self.assertEqual(r_plan.returncode, 0, r_plan.stderr + r_plan.stdout)
            r_dry = subprocess.run(
                [sys.executable, str(FLOW_RUNNER), "run", "--project-root", str(root), "--episode", "第01集", "--dry-run"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=60,
            )
            self.assertEqual(r_dry.returncode, 0, r_dry.stderr + r_dry.stdout)
            dry_json = json.loads(r_dry.stdout)
            self.assertTrue(dry_json["ok"])
            self.assertTrue(dry_json["dry_run"])
            self.assertEqual(dry_json["selected_count"], 3)

    def test_json_stdout_parser_structlog_and_multiline_payloads(self) -> None:
        # (a1) 单行 structlog 告警 JSON + 多行 indent=2 嵌套 character JSON
        char_stdout = (
            '{"event": "client.context_cookie_seed_unavailable", "level": "warning", '
            '"timestamp": "2026-11-25T11:17:56Z"}\n'
            '{\n'
            '  "status": "ok",\n'
            '  "character": {\n'
            '    "entity_id": "00000000-0000-4000-8000-000000000001",\n'
            '    "display_name": "杨惠敏",\n'
            '    "project_id": "00000000-0000-4000-8000-000000000002"\n'
            '  }\n'
            '}\n'
        )
        parsed_char = _parse_json_stdout(char_stdout)
        self.assertIsInstance(parsed_char, dict)
        self.assertEqual(parsed_char["status"], "ok")
        self.assertEqual(
            _extract_character_entity_id(parsed_char),
            "00000000-0000-4000-8000-000000000001",
        )

        # (a2) 混合普通日志文本 + structlog 告警 + 多行 video result JSON + 尾随 structlog 调试日志
        video_stdout = (
            "[INFO] Submitting video job to Flow {session=abc}\n"
            '{"event": "client.context_cookie_seed_unavailable", "level": "warning"}\n'
            "Waiting for render...\n"
            '{\n'
            '  "status": "ok",\n'
            '  "project_id": "00000000-0000-4000-8000-000000000002",\n'
            '  "video": {\n'
            '    "media_id": "vid-media-998877"\n'
            '  },\n'
            '  "credits_used": 10\n'
            '}\n'
            '{"event": "client.session_closed", "level": "debug"}\n'
            "[1] Done.\n"
        )
        parsed_vid = _parse_json_stdout(video_stdout)
        self.assertIsInstance(parsed_vid, dict)
        mid, pid, credits = _extract_media_meta(parsed_vid)
        self.assertEqual(mid, "vid-media-998877")
        self.assertEqual(pid, "00000000-0000-4000-8000-000000000002")
        self.assertEqual(credits, 10.0)

        # (a3) 仅含 structlog 告警、无业务 JSON 时返回 None
        only_warn = '{"event": "client.context_cookie_seed_unavailable", "level": "warning"}\n'
        self.assertIsNone(_parse_json_stdout(only_warn))

        # (a4) 前导告警 + 顶层对象数组（兼容 auth list --json）
        auth_stdout = (
            '{"event": "client.context_cookie_seed_unavailable", "level": "warning"}\n'
            '[\n  {"name": "default", "is_default": true}\n]\n'
        )
        self.assertEqual(_parse_json_stdout(auth_stdout), [{"name": "default", "is_default": True}])

        # (a5) credits / project_id / media_meta 多层嵌套提取兼容
        self.assertEqual(
            _extract_credits_remaining({"status": "ok", "data": {"credits": {"remaining": 10045.0}}}),
            10045.0,
        )
        self.assertEqual(
            _extract_project_id({"status": "ok", "project": {"project_id": "proj-xyz"}}),
            "proj-xyz",
        )
        self.assertEqual(
            _extract_media_meta({"project_id": "p-out", "credits_used": 20, "data": {"media_id": "m-in"}}),
            ("m-in", "p-out", 20.0),
        )

    def test_nested_character_entity_id_extraction_and_empty_reject(self) -> None:
        # (b1) 层级兼容优先级：character.entity_id > data.entity_id > 顶层 entity_id / id
        self.assertEqual(
            _extract_character_entity_id({"status": "ok", "character": {"entity_id": "eid-char"}}),
            "eid-char",
        )
        self.assertEqual(
            _extract_character_entity_id({"status": "ok", "data": {"entity_id": "eid-data"}}),
            "eid-data",
        )
        self.assertEqual(
            _extract_character_entity_id({"status": "ok", "data": {"character": {"entity_id": "eid-data-char"}}}),
            "eid-data-char",
        )
        self.assertEqual(
            _extract_character_entity_id({"entity_id": "eid-top"}),
            "eid-top",
        )
        self.assertEqual(
            _extract_character_entity_id({"id": "eid-top-id"}),
            "eid-top-id",
        )
        self.assertEqual(_extract_character_entity_id({"status": "ok"}), "")
        self.assertEqual(_extract_character_entity_id(None), "")

        # (b2) setup-characters 端到端单测（mock _run_gflow，0 联网）：
        #      1) 缺失 entity_id 时必须报错停机且不写入空 entity_id；
        #      2) 混合 structlog + 嵌套 character.entity_id 时精准落盘
        from argparse import Namespace
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wk = root / "中间文件" / "在制工作区" / "第01集"
            wk.mkdir(parents=True, exist_ok=True)
            ch = root / "分集" / "第01集" / "人物"
            yhm_p = _touch_png(ch / "杨惠敏_肖像.png")
            yhm_b = _touch_png(ch / "杨惠敏_主体.png")
            manifest = {
                "episode": "第01集",
                "flow_character_cards": [
                    {
                        "role_id": "杨惠敏",
                        "role_name": "杨惠敏",
                        "portrait_png": str(yhm_p),
                        "subject_png": str(yhm_b),
                    }
                ],
            }
            (wk / "第三棒_视频推流投喂总表.json").write_text(
                json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
            )
            mock_bin = Path(td) / "mock_gflow.cmd"
            mock_bin.touch()
            args = Namespace(
                gflow_bin=str(mock_bin),
                profile="fixture-account",
                daemon_state_file=str(Path(td) / "daemon_state.json"),
                ledger_path=str(Path(td) / "ledger.json"),
                min_gap_sec=0.0,
                max_per_hour=10,
                max_per_day=50,
                max_session_credits=120.0,
                max_daily_credits=400.0,
                min_remaining_credits=100.0,
                breaker_cooldown_sec=2700.0,
                project_root=str(root),
                episode="第01集",
                project_id="00000000-0000-4000-8000-000000000002",
                project_name="",
            )
            fake_bad = subprocess.CompletedProcess(
                args=[str(mock_bin)],
                returncode=0,
                stdout='{"event": "client.context_cookie_seed_unavailable", "level": "warning"}\n',
                stderr="",
            )
            with patch("flow_runner.subprocess.Popen", side_effect=AssertionError("real worker spawned")), \
                 patch("flow_runner._run_gflow", return_value=fake_bad):
                rc_bad = cmd_setup_characters(args)
            self.assertNotEqual(rc_bad, 0)
            state_path = wk / "flow_run_state.json"
            if state_path.is_file():
                st_bad = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertNotIn("杨惠敏", st_bad.get("characters") or {})

            fake_ok = subprocess.CompletedProcess(
                args=[str(mock_bin)],
                returncode=0,
                stdout=(
                    '{"event": "client.context_cookie_seed_unavailable", "level": "warning"}\n'
                    '{\n  "status": "ok",\n  "character": {\n'
                    '    "entity_id": "00000000-0000-4000-8000-000000000001",\n'
                    '    "display_name": "杨惠敏"\n  }\n}\n'
                ),
                stderr="",
            )
            with patch("flow_runner.subprocess.Popen", side_effect=AssertionError("real worker spawned")), \
                 patch("flow_runner._run_gflow", return_value=fake_ok):
                rc_ok = cmd_setup_characters(args)
            self.assertEqual(rc_ok, 0)
            st_ok = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                st_ok["characters"]["杨惠敏"]["entity_id"],
                "00000000-0000-4000-8000-000000000001",
            )

    def test_use_characters_entity_binding_and_max_refs_slot_budget(self) -> None:
        # (c) use_characters=True 时 character_entities 精准绑定与总槽位 len(ref_paths) + len(entities) <= max_refs 校验
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wk = root / "中间文件" / "在制工作区" / "第01集"
            wk.mkdir(parents=True, exist_ok=True)
            kf = root / "分集" / "第01集" / "首尾及关键帧"
            ch = root / "分集" / "第01集" / "人物"
            f1 = _touch_png(kf / "segment_57_镜头01_首帧.png")
            f2 = _touch_png(kf / "segment_57_镜头02_首帧.png")
            f3 = _touch_png(kf / "segment_57_镜头03_首帧.png")
            yhm_p = _touch_png(ch / "杨惠敏_肖像.png")
            yhm_b = _touch_png(ch / "杨惠敏_主体.png")
            xjy_p = _touch_png(ch / "谢晋元_肖像.png")
            xjy_b = _touch_png(ch / "谢晋元_主体.png")
            en = (
                "[1. Subject & Identity] Scout Yang Huimin and Colonel Xie Jinyuan stand at the riverbank. "
                "[7. Audio & SFX & Constraints] [Silent Emotional Acting — Lips Naturally Closed, No Spoken Dialogue, Pure Environment SFX Only]"
            )
            (wk / "flow_run_state.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "flow_project_id": "00000000-0000-4000-8000-000000000002",
                        "characters": {
                            "杨惠敏": {
                                "entity_id": "00000000-0000-4000-8000-000000000001",
                                "role_name": "杨惠敏",
                                "local_files": [str(yhm_p), str(yhm_b)],
                            },
                            "谢晋元": {
                                "entity_id": "00000000-0000-4000-8000-000000000003",
                                "role_name": "谢晋元",
                                "local_files": [str(xjy_p), str(xjy_b)],
                            },
                        },
                        "segments": {},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # 1) 合法边界：Veo r2v (max_refs=3): 1 本地首帧 + 2 已建档角色实体 = 3 <= 3；
            #              Omni r2v (max_refs=7): 2 本地首帧 + 2 已建档角色实体 = 4 <= 7
            manifest_ok = {
                "episode": "第01集",
                "aspect_ratio": "9:16",
                "segments": [
                    {
                        "segment": "segment_57",
                        "model_route": "Veo 3.1 Lite",
                        "video_mode": "Ingredients",
                        "gen_duration_sec": 8,
                        "duration_sec": 7.2,
                        "handles_trim_sec": 0.8,
                        "need_tail_frame": False,
                        "first_frame_path": str(f1),
                        "multimodal_ingredients_list": [str(f1), str(yhm_p), str(xjy_p)],
                        "raw_body": _make_raw_body(en),
                    },
                    {
                        "segment": "segment_58",
                        "model_route": "Omni Flash 1.2",
                        "video_mode": "Ingredients",
                        "gen_duration_sec": 6,
                        "duration_sec": 5.0,
                        "handles_trim_sec": 1.0,
                        "need_tail_frame": False,
                        "first_frame_path": str(f1),
                        "multimodal_ingredients_list": [str(f1), str(f2), str(yhm_p), str(xjy_p)],
                        "raw_body": _make_raw_body(en),
                    },
                ],
            }
            (wk / "第三棒_视频推流投喂总表.json").write_text(
                json.dumps(manifest_ok, ensure_ascii=False), encoding="utf-8"
            )
            plan_ok = build_flow_plan(
                root, "第01集", batch_size=3, as_of_date="2026-11-25", use_characters=True
            )
            self.assertTrue(plan_ok["ok"], plan_ok["errors"])
            j57, j58 = plan_ok["jobs"]
            self.assertEqual(j57["ref_count"], 1)
            self.assertEqual(len(j57["character_entities"]), 2)
            self.assertLessEqual(j57["ref_count"] + len(j57["character_entities"]), 3)
            self.assertEqual(j57["gflow_args"].count("--reference-entity"), 2)
            self.assertEqual(j57["gflow_args"].count("--reference-entity-name"), 2)
            self.assertIn("--project", j57["gflow_args"])
            self.assertIn("00000000-0000-4000-8000-000000000002", j57["gflow_args"])
            # 角色本地肖像已被 entity 替代，不再重复作为 --ref 传入
            self.assertNotIn(str(yhm_p.resolve()), j57["gflow_args"])
            self.assertNotIn(str(xjy_p.resolve()), j57["gflow_args"])

            self.assertEqual(j58["ref_count"], 2)
            self.assertEqual(len(j58["character_entities"]), 2)
            self.assertLessEqual(j58["ref_count"] + len(j58["character_entities"]), 7)

            # 2) 超槽位硬拦截：Veo r2v 含 3 张非角色图 + 1 位 roles 角色实体 => 4 > 3 必须报超限错
            manifest_over = {
                "episode": "第01集",
                "aspect_ratio": "9:16",
                "segments": [
                    {
                        "segment": "segment_59",
                        "model_route": "Veo 3.1 Lite",
                        "video_mode": "Ingredients",
                        "gen_duration_sec": 8,
                        "duration_sec": 7.2,
                        "handles_trim_sec": 0.8,
                        "need_tail_frame": False,
                        "first_frame_path": str(f1),
                        "roles": ["杨惠敏"],
                        "multimodal_ingredients_list": [str(f1), str(f2), str(f3)],
                        "raw_body": _make_raw_body(en),
                    }
                ],
            }
            (wk / "第三棒_视频推流投喂总表.json").write_text(
                json.dumps(manifest_over, ensure_ascii=False), encoding="utf-8"
            )
            plan_over = build_flow_plan(
                root, "第01集", batch_size=3, as_of_date="2026-11-25", use_characters=True
            )
            self.assertFalse(plan_over["ok"])
            self.assertTrue(any("超过上限 3" in e for e in plan_over["errors"]), plan_over["errors"])

    def test_classify_gflow_failure_waf_unusual_activity_and_quota_codes(self) -> None:
        kind_10, msg_10 = classify_gflow_failure(10, "", "WafRejectionError")
        self.assertEqual(kind_10, "AUTH_OR_CAPTCHA")
        self.assertIn("exit=10", msg_10)

        kind_unusual, msg_unusual = classify_gflow_failure(
            1, "", "API error: PUBLIC_ERROR_UNUSUAL_ACTIVITY detected"
        )
        self.assertEqual(kind_unusual, "AUTH_OR_CAPTCHA")
        self.assertIn("public_error_unusual_activity", msg_unusual)

        kind_waf_text, _ = classify_gflow_failure(1, "", "WafRejectionError: unusual activity")
        self.assertEqual(kind_waf_text, "AUTH_OR_CAPTCHA")

        kind_21, msg_21 = classify_gflow_failure(21, "", "Quota reached for model")
        self.assertEqual(kind_21, "RATE_LIMIT_OR_QUOTA")
        self.assertIn("exit=21", msg_21)

        kind_quota_text, msg_quota_text = classify_gflow_failure(1, "", "Daily quota reached")
        self.assertEqual(kind_quota_text, "RATE_LIMIT_OR_QUOTA")
        self.assertIn("quota reached", msg_quota_text)

    def test_enforce_realtime_pacing_slow_words_locks_and_preservation(self) -> None:
        raw_prompt = (
            "[1. Subject & Identity] 22-year-old female scout Yang Huimin with weathered unretouched skin and dark braids. "
            "[2. Action & Motion] The boat drifts very slowly while smoke rises very slowly; "
            "camera glides slowly, pans slowly, and tilts slowly as she turns her head slowly and he turns his head slowly while one turns their head slowly; "
            "slow steady tracking, Slow forward push, slow upward crane, slow slight drift, slow right pan, "
            "camera arcs gently in a gentle descent as pedestrians stroll and civilians are strolling along the bund. "
            "[6. Style & Lighting] 1937 gritty war documentary film grain, muted desaturated ochre and slate palette, anamorphic 35mm lens. "
            "[7. Audio & SFX & Constraints] [Silent Emotional Acting — Lips Naturally Closed, No Spoken Dialogue, Pure Environment SFX Only] SFX: distant shells."
        )
        # 常规时长 (> 3.5s)：去慢词 + 注入全局原速锁，不注入短镜头快起势锁，严禁破坏人物/画风/闭嘴锁
        out_long = _enforce_realtime_pacing(raw_prompt, actual_dur=5.16, gen_dur=6)
        self.assertIn("moves steadily", out_long)
        self.assertNotIn("drifts very slowly", out_long.lower())
        self.assertNotIn("very slowly", out_long.lower())
        self.assertIn("rises steadily", out_long)
        self.assertIn("glides steadily", out_long)
        self.assertIn("pans steadily", out_long)
        self.assertIn("tilts steadily", out_long)
        self.assertIn("turns her head naturally", out_long)
        self.assertIn("turns his head naturally", out_long)
        self.assertIn("turns their head naturally", out_long)
        self.assertIn("natural-pace steady", out_long)
        self.assertIn("Steady natural-pace forward", out_long)
        self.assertIn("steady natural-pace upward", out_long)
        self.assertIn("steady slight", out_long)
        self.assertIn("steady right pan", out_long)
        self.assertIn("arcs smoothly at natural speed", out_long)
        self.assertIn("steady descent", out_long)
        self.assertIn("pedestrians walk briskly", out_long)
        self.assertIn("civilians are walking briskly", out_long)
        self.assertIn(
            "Real-time 1x documentary playback speed, crisp natural motion physics, strictly no slow motion.",
            out_long,
        )
        self.assertNotIn("Immediate kinetic action", out_long)
        # 严禁破坏 [1. Subject] / [6. Style] / [7. Audio] 闭嘴锁
        self.assertIn("[1. Subject & Identity] 22-year-old female scout Yang Huimin with weathered unretouched skin and dark braids.", out_long)
        self.assertIn("[6. Style & Lighting] 1937 gritty war documentary film grain, muted desaturated ochre and slate palette, anamorphic 35mm lens.", out_long)
        self.assertIn("[Silent Emotional Acting — Lips Naturally Closed, No Spoken Dialogue, Pure Environment SFX Only]", out_long)

        # 词边界安全：strolled 不应被误替换为 walk brisklyed
        boundary_out = _enforce_realtime_pacing("Pedestrians strolled past the gate.", actual_dur=4.0, gen_dur=6)
        self.assertIn("strolled", boundary_out)
        self.assertNotIn("walk brisklyed", boundary_out)

        # 短镜头 (<= 3.5s)：额外注入快起势锁，且二次调用幂等不重复追加
        out_short = _enforce_realtime_pacing(raw_prompt, actual_dur=2.24, gen_dur=4)
        self.assertIn("strictly no slow motion.", out_short)
        self.assertIn(
            "Immediate kinetic action starting at 0.0s with full real-time urgency, no sluggish build-up.",
            out_short,
        )
        out_short_boundary = _enforce_realtime_pacing(raw_prompt, actual_dur=3.5, gen_dur=4)
        self.assertIn("Immediate kinetic action starting at 0.0s", out_short_boundary)
        out_idempotent = _enforce_realtime_pacing(out_short, actual_dur=2.24, gen_dur=4)
        self.assertEqual(out_idempotent.lower().count("no slow motion"), 1)
        self.assertEqual(out_idempotent.lower().count("immediate kinetic action"), 1)

    def test_pass_veo_duration_and_realtime_pacing_in_build_flow_plan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wk = root / "中间文件" / "在制工作区" / "第01集"
            wk.mkdir(parents=True, exist_ok=True)
            kf = root / "分集" / "第01集" / "首尾及关键帧"
            f16 = _touch_png(kf / "segment_16_镜头01_首帧.png")
            f25 = _touch_png(kf / "segment_25_镜头01_首帧.png")
            en16 = (
                "[1. Subject & Identity] 1937 Shanghai civilians. "
                "[2. Action & Motion] Crowd begins to stroll as camera glides slowly. "
                "[6. Style & Lighting] Gritty historical realism. "
                "[7. Audio & SFX & Constraints] [Silent Emotional Acting — Lips Naturally Closed, No Spoken Dialogue, Pure Environment SFX Only]"
            )
            en25 = (
                "[1. Subject & Identity] Dive bomber streaking over Zhabei roofs. "
                "[2. Action & Motion] Bomb drops in a slow forward plunge. "
                "[6. Style & Lighting] Gritty historical realism. "
                "[7. Audio & SFX & Constraints] [Silent Emotional Acting — Lips Naturally Closed, No Spoken Dialogue, Pure Environment SFX Only]"
            )
            manifest = {
                "episode": "第01集",
                "aspect_ratio": "9:16",
                "segments": [
                    {
                        "segment": "segment_16",
                        "model_route": "Veo 3.1 Lite",
                        "video_mode": "Frames",
                        "gen_duration_sec": 6,
                        "duration_sec": 5.16,
                        "first_frame_path": str(f16),
                        "raw_body": _make_raw_body(en16),
                    },
                    {
                        "segment": "segment_25",
                        "model_route": "Veo 3.1 Lite",
                        "video_mode": "Frames",
                        "gen_duration_sec": 4,
                        "duration_sec": 2.24,
                        "first_frame_path": str(f25),
                        "raw_body": _make_raw_body(en25),
                    },
                ],
            }
            (wk / "第三棒_视频推流投喂总表.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

            # 默认 pass_veo_duration=False：veo-lite 省略 --duration，但原速锁默认生效
            plan_default = build_flow_plan(root, "第01集", batch_size=3, as_of_date="2026-11-25")
            self.assertTrue(plan_default["ok"], plan_default["errors"])
            j16_def, j25_def = plan_default["jobs"]
            self.assertNotIn("--duration", j16_def["gflow_args"])
            self.assertNotIn("--duration", j25_def["gflow_args"])
            self.assertIn("strictly no slow motion", j16_def["gflow_args"][2])
            self.assertIn("walk briskly", j16_def["gflow_args"][2])
            self.assertIn("glides steadily", j16_def["gflow_args"][2])
            self.assertNotIn("Immediate kinetic action", j16_def["gflow_args"][2])
            self.assertIn("Immediate kinetic action starting at 0.0s", j25_def["gflow_args"][2])

            # pass_veo_duration=True：veo-lite 精准透传 --duration <gen_dur>
            plan_dur = build_flow_plan(root, "第01集", batch_size=3, as_of_date="2026-11-25", pass_veo_duration=True)
            self.assertTrue(plan_dur["ok"], plan_dur["errors"])
            j16_dur, j25_dur = plan_dur["jobs"]
            idx16 = j16_dur["gflow_args"].index("--duration")
            self.assertEqual(j16_dur["gflow_args"][idx16 + 1], "6")
            idx25 = j25_dur["gflow_args"].index("--duration")
            self.assertEqual(j25_dur["gflow_args"][idx25 + 1], "4")

            # realtime_pacing=False 时可关闭原速改写
            plan_nopace = build_flow_plan(root, "第01集", batch_size=3, as_of_date="2026-11-25", realtime_pacing=False)
            self.assertTrue(plan_nopace["ok"], plan_nopace["errors"])
            self.assertIn("glides slowly", plan_nopace["jobs"][0]["gflow_args"][2])
            self.assertNotIn("strictly no slow motion", plan_nopace["jobs"][0]["gflow_args"][2])

    def test_veo_default_eight_second_handles_remove_tail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "中间文件" / "在制工作区" / "第01集"
            work.mkdir(parents=True)
            head = _touch_png(work / "head.png")
            tail = _touch_png(work / "tail.png")
            segments = [
                {"segment": f"segment_{duration:02}", "model_route": "Veo 3.1 Lite",
                 "video_mode": "Frames", "gen_duration_sec": duration, "duration_sec": duration,
                 "first_frame_path": str(head), "last_frame_path": str(tail),
                 "raw_body": _make_raw_body("The camera tracks the darkening horizon.")}
                for duration in (4, 6)
            ]
            (work / "第三棒_视频推流投喂总表.json").write_text(
                json.dumps({"episode": "第01集", "aspect_ratio": "9:16", "segments": segments}),
                encoding="utf-8",
            )
            for explicit in (False, True):
                plan = build_flow_plan(root, "第01集", pass_veo_duration=explicit)
                self.assertTrue(plan["ok"], plan["errors"])
                for duration, job in zip((4, 6), plan["jobs"]):
                    with self.subTest(duration=duration, explicit=explicit):
                        self.assertEqual(job["duration_sec"], duration)
                        self.assertEqual(job["effective_duration_sec"], duration if explicit else 8)
                        self.assertEqual(job["handles_trim_sec"], 0.0 if explicit else 8 - duration)
                        self.assertIs(job["tail_frame_attached"], explicit)
                        self.assertIs("-e" in job["gflow_args"], explicit)
                        self.assertIs("--duration" in job["gflow_args"], explicit)

    def test_omni_prompt_keeps_shot_constraints_and_native_dialogue(self) -> None:
        shot_constraint = "In a single unbroken shot, no scene cuts."
        text_constraint = "No on-screen text or subtitles."
        speech = 'She speaks in clear Mandarin Chinese: "我们走吧。"'
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "中间文件" / "在制工作区" / "第01集"
            work.mkdir(parents=True)
            head = _touch_png(work / "head.png")
            segments = [
                {"segment": "segment_01", "model_route": "omni-1.2-flash", "video_mode": "Frames",
                 "duration_sec": 6, "first_frame_path": str(head),
                 "raw_body": _make_raw_body(f"{shot_constraint} She walks quietly. No dialogue. {text_constraint}")},
                {"segment": "segment_02", "model_route": "omni-1.2-flash", "video_mode": "Frames",
                 "duration_sec": 6, "first_frame_path": str(head), "native_speech": True,
                 "raw_body": _make_raw_body(f"{shot_constraint} {speech} {text_constraint}")},
                {"segment": "segment_03", "model_route": "omni-1.2-flash", "video_mode": "Frames",
                 "duration_sec": 6, "first_frame_path": str(head), "audio_strategy": "SKIP_FLOW_OMNI_NATIVE",
                 "raw_body": _make_raw_body(f"{shot_constraint}\n- [0-2s] {speech}\n{text_constraint}")},
            ]
            (work / "第三棒_视频推流投喂总表.json").write_text(
                json.dumps({"episode": "第01集", "aspect_ratio": "9:16", "segments": segments}, ensure_ascii=False),
                encoding="utf-8",
            )
            plan = build_flow_plan(root, "第01集")
            self.assertTrue(plan["ok"], plan["errors"])
            for job in plan["jobs"]:
                prompt = job["gflow_args"][2]
                with self.subTest(segment=job["segment_id"]):
                    self.assertIn(shot_constraint, prompt)
                    self.assertIn(text_constraint, prompt)
                    self.assertIn("No dialogue." if job["segment_id"] == "segment_01" else speech, prompt)
                    self.assertNotIn("Silent Emotional Acting", prompt)

    def test_video_quota_defaults_and_preserved_waf_wall(self) -> None:
        from datetime import datetime, timezone
        from flow_plan_builder import render_progress_markdown
        from flow_runner import _make_policy, build_parser
        from flow_traffic_guard import EXIT_OK, EXIT_TRAFFIC_CAP, TrafficGovernor, TrafficPolicy

        tp = TrafficPolicy()
        self.assertEqual(tp.max_per_hour, 12)
        self.assertEqual(tp.waf_recovery_max_per_hour, 6)
        self.assertEqual(tp.video_waf_recovery_gap_sec, 90.0)
        self.assertEqual(tp.r2v_extra_gap_sec, 20.0)
        self.assertEqual(tp.upscale_after_video_cooldown_sec, 600.0)
        self.assertEqual(tp.max_per_day, 0)
        self.assertEqual(tp.waf_recovery_max_per_day, 0)
        self.assertEqual(tp.max_daily_credits, 0.0)
        self.assertFalse(tp.apply_peak_slowdown)
        # 死守红线与共用 WAF 墙不动
        self.assertEqual(tp.max_recaptcha_per_window, 8)
        self.assertEqual(tp.peak_max_recaptcha_per_window, 6)
        self.assertEqual(tp.min_gap_sec, 35.0)
        self.assertEqual(tp.max_session_credits, 120.0)
        self.assertEqual(tp.min_remaining_credits, 100.0)

        parser = build_parser()
        args_run = parser.parse_args(["run", "--project-root", ".", "--episode", "第01集"])
        self.assertEqual(args_run.batch_size, 4)
        self.assertEqual(args_run.max_waves, 1)
        self.assertEqual(args_run.cooldown_min, 75.0)
        self.assertEqual(args_run.cooldown_max, 105.0)
        self.assertEqual(args_run.wave_rest_min, 720.0)
        self.assertEqual(args_run.wave_rest_max, 900.0)
        self.assertEqual(args_run.session_mode, "auto")
        pol_def = _make_policy(args_run)
        self.assertEqual(pol_def.max_per_hour, 12)
        self.assertEqual(pol_def.max_per_day, 0)
        self.assertEqual(pol_def.max_daily_credits, 0.0)
        self.assertEqual(pol_def.max_recaptcha_per_window, 8)
        self.assertEqual(pol_def.upscale_after_video_cooldown_sec, 600.0)

        # 验证 CLI 参数覆写能力保留（8 与 0）
        args_ovr = parser.parse_args([
            "run", "--project-root", ".", "--episode", "第01集",
            "--max-per-hour", "8", "--max-per-day", "24", "--max-daily-credits", "500",
        ])
        pol_ovr = _make_policy(args_ovr)
        self.assertEqual(pol_ovr.max_per_hour, 8)
        self.assertEqual(pol_ovr.max_per_day, 24)
        self.assertEqual(pol_ovr.max_daily_credits, 500.0)

        args_ovr_high = parser.parse_args([
            "run", "--project-root", ".", "--episode", "第01集",
            "--max-per-hour", "13", "--max-daily-credits", "800",
        ])
        pol_ovr_high = _make_policy(args_ovr_high)

        args_zero = parser.parse_args([
            "run", "--project-root", ".", "--episode", "第01集", "--max-per-hour", "0",
        ])
        pol_zero = _make_policy(args_zero)
        self.assertEqual(pol_zero.max_per_hour, 0)

        # 验证默认 max_per_hour=12 第 13 条触发 EXIT_TRAFFIC_CAP (42)，--max-per-hour 13 第 13 条放行第 14 条拦截，
        # 以及 --max-per-hour 0 仍保持 "10/不限(受<=8/10m约束)" 兼容语义
        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "ledger.json"
            gov = TrafficGovernor(ledger)
            # 固定非高峰 UTC 06:00 时间戳
            base_ts = datetime(2026, 11, 27, 6, 0, 0, tzinfo=timezone.utc).timestamp()

            def _make_events(n: int) -> list[dict]:
                return [
                    {
                        "ts": base_ts - 1200.0 - i * 40.0,  # 20 分钟前（在 1h 内、但在 10m WAF 窗外）
                        "submit_start_ts": base_ts - 1200.0 - i * 40.0,
                        "action": "i2v",
                        "episode": "第01集",
                        "segment": f"segment_{i + 1:02d}",
                        "credits": 10.0,
                        "outcome": "OK",
                        "exit_code": 0,
                        "recaptcha_tokens": 1,
                        "quota_units": 1,
                    }
                    for i in range(n)
                ]

            ledger.write_text(json.dumps({"version": 2, "events": _make_events(12)}, ensure_ascii=False), encoding="utf-8")
            ok_12, _, reason_12, rc_12 = gov.check_pre_submit(10.0, 0.0, pol_def, current_ts=base_ts)
            self.assertFalse(ok_12)
            self.assertEqual(rc_12, EXIT_TRAFFIC_CAP)
            self.assertIn("单 Profile 每小时视频上限 (12/12", reason_12)

            ok_13_allow, _, reason_13_allow, rc_13_allow = gov.check_pre_submit(10.0, 0.0, pol_ovr_high, current_ts=base_ts)
            self.assertTrue(ok_13_allow, reason_13_allow)
            self.assertEqual(rc_13_allow, EXIT_OK)

            ledger.write_text(json.dumps({"version": 2, "events": _make_events(13)}, ensure_ascii=False), encoding="utf-8")
            ok_13_block, _, reason_13_block, rc_13_block = gov.check_pre_submit(10.0, 0.0, pol_ovr_high, current_ts=base_ts)
            self.assertFalse(ok_13_block)
            self.assertEqual(rc_13_block, EXIT_TRAFFIC_CAP)
            self.assertIn("单 Profile 每小时视频上限 (13/13", reason_13_block)

            # 验证默认 max_daily_credits=0（无单日积分上限）高消耗正常放行，显式 --max-daily-credits 500 才拦截
            heavy_events = [
                {
                    "ts": base_ts - 7200.0 - i * 60.0,  # 2 小时前（在 24h 内、但在 1h 窗外）
                    "submit_start_ts": base_ts - 7200.0 - i * 60.0,
                    "action": "i2v",
                    "episode": "第01集",
                    "segment": f"segment_{i + 1:02d}",
                    "credits": 100.0,
                    "outcome": "OK",
                    "exit_code": 0,
                    "recaptcha_tokens": 1,
                    "quota_units": 1,
                }
                for i in range(9)
            ]
            ledger.write_text(json.dumps({"version": 2, "events": heavy_events}, ensure_ascii=False), encoding="utf-8")
            ok_uncapped, _, reason_uncapped, rc_uncapped = gov.check_pre_submit(60.0, 0.0, pol_def, current_ts=base_ts)
            self.assertTrue(ok_uncapped, reason_uncapped)
            self.assertEqual(rc_uncapped, EXIT_OK)
            ok_capped, _, reason_capped, rc_capped = gov.check_pre_submit(60.0, 0.0, pol_ovr, current_ts=base_ts)
            self.assertFalse(ok_capped)
            self.assertEqual(rc_capped, EXIT_TRAFFIC_CAP)
            self.assertIn("24 小时积分预算", reason_capped)

            # 验证默认 max_per_day=0（官方无单日视频次数上限）24h 跑满 65 条仍放行，仅显式 --max-per-day 24 才拦截
            day_heavy_events = [
                {
                    "ts": base_ts - 7200.0 - i * 300.0,  # 2h~7.5h 前（在 24h 内、但在 1h 窗外）
                    "submit_start_ts": base_ts - 7200.0 - i * 300.0,
                    "action": "i2v",
                    "episode": "第01集",
                    "segment": f"seg_day_{i + 1:02d}",
                    "credits": 1.0,
                    "outcome": "OK",
                    "exit_code": 0,
                    "recaptcha_tokens": 1,
                    "quota_units": 1,
                }
                for i in range(65)
            ]
            ledger.write_text(json.dumps({"version": 2, "events": day_heavy_events}, ensure_ascii=False), encoding="utf-8")
            ok_day_uncapped, _, reason_day_uncapped, rc_day_uncapped = gov.check_pre_submit(10.0, 0.0, pol_def, current_ts=base_ts)
            self.assertTrue(ok_day_uncapped, reason_day_uncapped)
            self.assertEqual(rc_day_uncapped, EXIT_OK)
            ok_day_capped, _, reason_day_capped, rc_day_capped = gov.check_pre_submit(10.0, 0.0, pol_ovr, current_ts=base_ts)
            self.assertFalse(ok_day_capped)
            self.assertEqual(rc_day_capped, EXIT_TRAFFIC_CAP)
            self.assertIn("24 小时防过度次数上限", reason_day_capped)

            ledger.write_text(json.dumps({"version": 2, "events": _make_events(8)}, ensure_ascii=False), encoding="utf-8")
            ok_8_block, _, reason_8_block, rc_8_block = gov.check_pre_submit(10.0, 0.0, pol_ovr, current_ts=base_ts)
            self.assertFalse(ok_8_block)
            self.assertEqual(rc_8_block, EXIT_TRAFFIC_CAP)
            self.assertIn("单 Profile 每小时视频上限 (8/8", reason_8_block)

            ledger.write_text(json.dumps({"version": 2, "events": _make_events(10)}, ensure_ascii=False), encoding="utf-8")
            s_off = gov.summarize(pol_zero, current_ts=base_ts)
            self.assertEqual(s_off["hour_count"], 10)
            self.assertEqual(s_off["max_per_hour"], 0)
            self.assertEqual(s_off["next_hour_slot_wait_sec"], 0.0)
            ok_off, wait_off, reason_off, rc_off = gov.check_pre_submit(10.0, 0.0, pol_zero, current_ts=base_ts)
            self.assertTrue(ok_off, reason_off)
            self.assertEqual(wait_off, 0.0)
            self.assertEqual(rc_off, EXIT_OK)

            md = render_progress_markdown({"episode": "第01集", "project_root": td, "jobs": []}, {}, s_off, "flow_runner.py")
            self.assertIn("10/不限(受<=8/10m约束)", md)
            self.assertNotIn("10/0", md)

            pol_two = TrafficPolicy(max_per_hour=2)
            s_on = gov.summarize(pol_two, current_ts=base_ts)
            self.assertEqual(s_on["hour_count"], 10)
            self.assertGreater(s_on["next_hour_slot_wait_sec"], 0.0)
            ok_on, _, reason_on, rc_on = gov.check_pre_submit(10.0, 0.0, pol_two, current_ts=base_ts)
            self.assertFalse(ok_on)
            self.assertEqual(rc_on, EXIT_TRAFFIC_CAP)
            self.assertIn("滚动 1 小时安全上限", reason_on)

    def test_neutral_character_name_validation_and_deterministic_cache(self) -> None:
        from flow_project_index import (
            is_valid_neutral_character_name,
            resolve_neutral_character_name,
            sha256_file_hex,
        )
        from flow_runner import _stage_neutral_ref_args

        # 1) 中性代号门禁：放行纯英文中性代号，硬拒中文、@ 符号与历史公众人物真名
        for good in ("RoleScoutA", "RoleScoutB", "RoleOfficerA", "RoleCommanderA", "RolePoliceA", "RoleChildA", "RoleCast01"):
            ok, msg = is_valid_neutral_character_name(good)
            self.assertTrue(ok, f"{good} 应通过校验: {msg}")
        for bad in ("杨惠敏", "@RoleScoutA", "YangHuimin", "Xie_Jinyuan", "SunYuanliang", "RoleYangA", "ChiangKaiShek", "Role Scout"):
            ok, _ = is_valid_neutral_character_name(bad)
            self.assertFalse(ok, f"{bad} 应被中性代号门禁拦截")

        self.assertEqual(resolve_neutral_character_name("杨惠敏"), "RoleScoutA")
        self.assertEqual(resolve_neutral_character_name("未知角色甲"), "RoleCast01")

        # 2) 工作区确定性脱敏缓存 neutral_refs_cache/<sha256_12>_<neutral_stem>.png（幂等且不暴露中文）
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_frame = _touch_png(root / "segment_57_镜头01_首帧.png")
            src_portrait = _touch_png(root / "杨惠敏_肖像.png")
            cache_dir = root / "neutral_refs_cache"

            argv = ["video", "r2v", "prompt", "--ref", str(src_frame), "--image", str(src_portrait)]
            recs_1: list[dict] = []
            with _stage_neutral_ref_args(argv, cache_dir=cache_dir, stem_prefix="RoleScoutA", upload_records=recs_1) as s1:
                staged_frame = Path(s1[4])
                staged_port = Path(s1[6])
                self.assertEqual(staged_frame.parent.resolve(), cache_dir.resolve())
                self.assertEqual(staged_port.parent.resolve(), cache_dir.resolve())
                self.assertTrue(staged_frame.name.isascii())
                self.assertTrue(staged_port.name.isascii())
                self.assertNotIn("杨惠敏", staged_port.name)
                self.assertNotIn("镜头", staged_frame.name)
                self.assertTrue(staged_frame.name.startswith(sha256_file_hex(src_frame)[:12] + "_ref"))
                self.assertTrue(staged_port.name.startswith(sha256_file_hex(src_portrait)[:12] + "_char_RoleScoutA_face"))

            # 退出上下文后确定性缓存文件持久化留存，二次调用命中完全相同路径
            self.assertTrue(staged_frame.is_file())
            self.assertTrue(staged_port.is_file())
            self.assertEqual(len(recs_1), 2)
            with _stage_neutral_ref_args(argv, cache_dir=cache_dir, stem_prefix="RoleScoutA") as s2:
                self.assertEqual(s2[4], str(staged_frame))
                self.assertEqual(s2[6], str(staged_port))

            # 3) 超大不透明 PNG (>512KB, >1920长边) 自动转高质量 <=1920 长边 JPEG；
            #    已有原格式精确匹配缓存时保留原文件（保 gflow.db 0 上传复用）；透明 RGBA 保留 PNG
            from PIL import Image
            import random
            rng = random.Random(42)
            big_png = root / "segment_58_镜头01_首帧.png"
            # 生成带高频噪点的 1530x2720 不透明图（PNG 必然远超 512KB）
            im_big = Image.effect_noise((1530, 2720), 60).convert("RGB")
            im_big.save(big_png, format="PNG")
            self.assertGreater(big_png.stat().st_size, 512 * 1024)
            big_sha12 = sha256_file_hex(big_png)[:12]

            argv_big = ["video", "i2v", "prompt", "-i", str(big_png)]
            recs_big: list[dict] = []
            with _stage_neutral_ref_args(argv_big, cache_dir=cache_dir, upload_records=recs_big) as sb1:
                staged_jpg = Path(sb1[4])
                self.assertEqual(staged_jpg.suffix, ".jpg")
                self.assertTrue(staged_jpg.name.startswith(f"{big_sha12}_start"))
                self.assertLess(staged_jpg.stat().st_size, big_png.stat().st_size // 3)
                with Image.open(staged_jpg) as im_out:
                    self.assertLessEqual(max(im_out.size), 1920)
            # 二次调用幂等命中同一 .jpg
            with _stage_neutral_ref_args(argv_big, cache_dir=cache_dir) as sb2:
                self.assertEqual(sb2[4], str(staged_jpg))

            # 若同名原格式 .png 已提前落盘缓存且哈希一致（如已入库 gflow.db 的 segment_06），直接沿用防二次上传
            pre_png = root / "segment_06_预传.png"
            im_big.save(pre_png, format="PNG")
            pre_sha = sha256_file_hex(pre_png)
            pre_cached = cache_dir / f"{pre_sha[:12]}_start.png"
            pre_cached.write_bytes(pre_png.read_bytes())
            with _stage_neutral_ref_args(["video", "i2v", "p", "-i", str(pre_png)], cache_dir=cache_dir) as sp1:
                self.assertEqual(Path(sp1[4]).resolve(), pre_cached.resolve())

            # 含真实半透明像素的超大 RGBA PNG 绝不转 JPEG 破坏透明通道
            alpha_png = root / "透明贴图.png"
            im_alpha = Image.effect_noise((900, 1600), 60).convert("RGBA")
            im_alpha.putpixel((0, 0), (10, 20, 30, 128))
            im_alpha.save(alpha_png, format="PNG")
            self.assertGreater(alpha_png.stat().st_size, 512 * 1024)
            with _stage_neutral_ref_args(["video", "i2v", "p", "-i", str(alpha_png)], cache_dir=cache_dir) as sa1:
                self.assertEqual(Path(sa1[4]).suffix, ".png")

    def test_multi_project_index_neutral_chars_rebind_and_cross_project_upscale(self) -> None:
        from argparse import Namespace
        from unittest.mock import patch
        from flow_runner import (
            cmd_rebind_plan,
            cmd_register_project,
            cmd_run,
            cmd_setup_characters,
            cmd_sync_index,
            cmd_upscale,
        )
        from flow_traffic_guard import EXIT_TRAFFIC_CAP, EXIT_VALIDATION_ERROR

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wk = root / "中间文件" / "在制工作区" / "第01集"
            raw_dir = wk / "原始生成视频"
            kf = root / "分集" / "第01集" / "首尾及关键帧"
            ch = root / "分集" / "第01集" / "人物"
            raw_dir.mkdir(parents=True, exist_ok=True)
            f57 = _touch_png(kf / "segment_57_镜头01_首帧.png")
            f57.write_bytes(f57.read_bytes() + b"FRAME_57_BYTES")
            f53 = _touch_png(kf / "segment_53_镜头01_首帧.png")
            f53.write_bytes(f53.read_bytes() + b"FRAME_53_BYTES")
            yhm_p = _touch_png(ch / "杨惠敏_肖像.png")
            yhm_p.write_bytes(yhm_p.read_bytes() + b"PORTRAIT_SCOUT_A")
            yhm_b = _touch_png(ch / "杨惠敏_主体.png")
            yhm_b.write_bytes(yhm_b.read_bytes() + b"BODY_SCOUT_A")
            cop_p = _touch_png(ch / "租界执勤交警_肖像.png")
            cop_p.write_bytes(cop_p.read_bytes() + b"PORTRAIT_POLICE_A")
            cop_b = _touch_png(ch / "租界执勤交警_主体.png")
            cop_b.write_bytes(cop_b.read_bytes() + b"BODY_POLICE_A")

            old_mp4 = raw_dir / "segment_01.mp4"
            old_mp4.write_bytes(b"0" * 4096)
            new_mp4 = raw_dir / "segment_57.mp4"

            # 构造老项目（满 50 段 DONE）+ 1 条待跑定制 native_speech r2v (segment_57) + 1 条待跑 i2v (segment_53)
            old_pid = "proj-old-0001"
            new_pid = "proj-new-0002"
            seg_states = {
                f"segment_{i:02d}": {
                    "status": "DONE",
                    "media_id": f"mid-old-{i:02d}",
                    "out_file": str(old_mp4 if i == 1 else (raw_dir / f"segment_{i:02d}.mp4")),
                    "size_bytes": 4096,
                    "credits_used": 10.0,
                    "model": "veo-lite",
                    "subcmd": "i2v",
                    "wave_id": 1,
                }
                for i in range(1, 51)
            }
            (wk / "flow_run_state.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "flow_project_id": old_pid,
                        "characters": {
                            "杨惠敏": {
                                "entity_id": "old-zh-eid-1",
                                "role_name": "杨惠敏",
                                "local_files": [str(yhm_p), str(yhm_b)],
                            }
                        },
                        "segments": seg_states,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            custom_prompt_57 = "[1. Subject & Identity] Young female scout runs along the riverbank shouting '快跑！'."
            plan_data = {
                "ok": True,
                "episode": "第01集",
                "project_root": str(root),
                "flow_character_cards": [
                    {"role_id": "杨惠敏", "role_name": "杨惠敏", "portrait_png": str(yhm_p), "subject_png": str(yhm_b)},
                    {"role_id": "租界执勤交警", "role_name": "租界执勤交警", "portrait_png": str(cop_p), "subject_png": str(cop_b)},
                ],
                "jobs": [
                    {
                        "segment_id": "segment_01",
                        "actionable": True,
                        "status": "READY",
                        "subcmd": "i2v",
                        "video_mode": "Frames",
                        "duration_sec": 8,
                        "model_alias": "veo-lite",
                        "est_credits": 10.0,
                        "out_file": str(old_mp4),
                        "wave_id": 1,
                        "gflow_args": ["video", "i2v", "old prompt", "-i", str(f53), "--project", old_pid],
                    },
                    {
                        "segment_id": "segment_53",
                        "actionable": True,
                        "status": "READY",
                        "subcmd": "i2v",
                        "video_mode": "Frames",
                        "duration_sec": 6,
                        "model_alias": "omni-1.2-flash",
                        "est_credits": 20.0,
                        "out_file": str(raw_dir / "segment_53.mp4"),
                        "wave_id": 18,
                        "native_speech": False,
                        "gflow_args": ["video", "i2v", "silent scene", "--ref", str(f53), "--project", old_pid, "--profile", "acct_main"],
                    },
                    {
                        "segment_id": "segment_57",
                        "actionable": True,
                        "status": "READY",
                        "subcmd": "r2v",
                        "video_mode": "Ingredients",
                        "duration_sec": 6,
                        "model_alias": "omni-1.2-flash",
                        "est_credits": 20.0,
                        "out_file": str(new_mp4),
                        "wave_id": 19,
                        "ref_count": 2,
                        "character_entities": [],
                        "native_speech": True,
                        "audio_strategy": "SKIP_FLOW_OMNI_NATIVE",
                        "input_hashes": {},
                        "gflow_args": [
                            "video", "r2v", custom_prompt_57,
                            "--ref", str(f57),
                            "--ref", str(yhm_p),
                            "--aspect", "9:16", "--model", "omni-1.2-flash", "--duration", "6",
                            "--count", "1", "--max-credits", "40", "--out-file", str(new_mp4),
                            "--json", "--project", old_pid, "--profile", "acct_main",
                        ],
                    },
                ],
            }
            (wk / "flow_run_plan.json").write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")
            (wk / "第三棒_视频推流投喂总表.json").write_text(
                json.dumps({"episode": "第01集", "flow_character_cards": plan_data["flow_character_cards"]}, ensure_ascii=False),
                encoding="utf-8",
            )
            ledger_path = str(Path(td) / "ledger.json")

            daemon_state_path = str(Path(td) / "daemon_state.json")
            mock_bin = Path(td) / "mock_gflow.cmd"
            mock_bin.touch()

            def _base_ns(**kw: object) -> Namespace:
                base = dict(
                    gflow_bin=str(mock_bin), profile="acct_main", daemon_state_file=daemon_state_path,
                    ledger_path=ledger_path, min_gap_sec=0.0, max_per_hour=0, max_per_day=36,
                    max_session_credits=120.0, max_daily_credits=600.0, min_remaining_credits=100.0,
                    breaker_cooldown_sec=2700.0, max_recaptcha_10m=8, char_cooldown_sec=900.0,
                    upscale_post_video_cooldown=0.0, browser_engine="auto",
                    project_root=str(root), episode="第01集",
                )
                base.update(kw)
                return Namespace(**base)

            # 1) sync-index 同步老项目 50 段与中性角色映射
            self.assertEqual(cmd_sync_index(_base_ns(role_alias=["杨惠敏=RoleScoutA,租界执勤交警=RolePoliceA"], rotate_every_segments=50, archive_project="", note="")), 0)
            idx_data = json.loads((wk / "flow_project_index.json").read_text(encoding="utf-8"))
            self.assertEqual(idx_data["projects"][old_pid]["submitted_count"], 50)
            self.assertEqual(len(idx_data["segment_projects"]), 50)
            self.assertEqual(idx_data["neutral_role_aliases"]["杨惠敏"], "RoleScoutA")

            # 2) 老项目已满 50 段，cmd_run 必须拦截防继续向老项目堆段
            rc_blocked = cmd_run(
                _base_ns(
                    batch_size=3, allow_large_batch=False, as_of_date=None, flow_tier="paid",
                    use_characters=False, max_credits_per_job=None, project_id="", project_name="",
                    wave=0, max_waves=1, segments="segment_53", limit=1, dry_run=False,
                    rebuild_plan=False, force=False, retry_uncertain=False, skip_credit_probe=True,
                    cooldown_min=0.0, cooldown_max=0.0, wave_rest_min=0.0, wave_rest_max=0.0, timeout=60,
                    allow_over_project_cap=False, rotate_every_segments=50, session_mode="cold",
                )
            )
            self.assertEqual(rc_blocked, EXIT_VALIDATION_ERROR)

            # 3) register-project 登记新项目并归档老项目
            self.assertEqual(cmd_register_project(_base_ns(project_id=new_pid, title="EP01-P2", archive_previous=True, no_activate=False, note="")), 0)
            idx_after_reg = json.loads((wk / "flow_project_index.json").read_text(encoding="utf-8"))
            self.assertEqual(idx_after_reg["active_project_id"], new_pid)
            self.assertEqual(idx_after_reg["projects"][old_pid]["status"], "archived")
            self.assertEqual(idx_after_reg["projects"][new_pid]["status"], "active")

            # 4) setup-characters（仅新项目 + portrait-only + only-used-in-pending）：
            #    仅创建 RoleScoutA（跳过未使用的 租界执勤交警），且 --name 与 --image 100% 纯 ASCII 脱敏
            char_calls: list[list[str]] = []

            def _fake_char_gflow(_bin: str, argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                char_calls.append(list(argv))
                return subprocess.CompletedProcess(
                    args=["gflow", *argv],
                    returncode=0,
                    stdout=json.dumps({"status": "ok", "character": {"entity_id": "new-neutral-eid-scoutA"}}),
                    stderr="",
                )

            with patch("flow_runner.find_gflow_bin", return_value=str(mock_bin)), \
                 patch("flow_runner._run_gflow", side_effect=_fake_char_gflow):
                rc_char = cmd_setup_characters(
                    _base_ns(
                        project_id=new_pid, project_name="", role_alias=[],
                        portrait_only=True, only_used_in_pending=True, roles="", rebind_plan=False,
                    )
                )
            self.assertEqual(rc_char, 0)
            self.assertEqual(len(char_calls), 1)
            self.assertIn("--name", char_calls[0])
            self.assertEqual(char_calls[0][char_calls[0].index("--name") + 1], "RoleScoutA")
            self.assertNotIn("--body-image", char_calls[0])
            staged_img = Path(char_calls[0][char_calls[0].index("--image") + 1])
            self.assertEqual(staged_img.parent.resolve(), (wk / "neutral_refs_cache").resolve())
            self.assertTrue(staged_img.name.isascii())
            self.assertNotIn("杨惠敏", staged_img.name)

            # 5) rebind-plan 原地无损切换未完成段至新项目并绑定中性人物卡（保留定制字段与老段不动）
            self.assertEqual(cmd_rebind_plan(_base_ns(project_id=new_pid, segments="", no_use_characters=False, include_done=False, dry_run=False)), 0)
            self.assertTrue((wk / "flow_run_plan.backup_pre_rebind.json").is_file())
            rebound_plan = json.loads((wk / "flow_run_plan.json").read_text(encoding="utf-8"))
            j01, j53, j57 = rebound_plan["jobs"]
            # 老段已完成，保持 old_pid 不变
            self.assertEqual(j01["gflow_args"][j01["gflow_args"].index("--project") + 1], old_pid)
            # 未完成 i2v 段切换至 new_pid，保留 native_speech=False
            self.assertEqual(j53["gflow_args"][j53["gflow_args"].index("--project") + 1], new_pid)
            self.assertFalse(j53["native_speech"])
            # 未完成 r2v 段切换至 new_pid，保留定制 prompt/native_speech/audio_strategy，并消除杨惠敏肖像 --ref 改用中性人物卡
            self.assertEqual(j57["gflow_args"][2], custom_prompt_57)
            self.assertTrue(j57["native_speech"])
            self.assertEqual(j57["audio_strategy"], "SKIP_FLOW_OMNI_NATIVE")
            self.assertEqual(j57["ref_count"], 1)
            self.assertEqual(j57["gflow_args"].count("--ref"), 1)
            self.assertIn(str(f57), j57["gflow_args"])
            self.assertNotIn(str(yhm_p), j57["gflow_args"])
            self.assertEqual(j57["gflow_args"][j57["gflow_args"].index("--reference-entity") + 1], "new-neutral-eid-scoutA")
            self.assertEqual(j57["gflow_args"][j57["gflow_args"].index("--reference-entity-name") + 1], "RoleScoutA")
            self.assertEqual(j57["gflow_args"][j57["gflow_args"].index("--project") + 1], new_pid)

            # 6) 先验证建卡后默认 15m 硬冷却（char_cooldown_sec=900.0）挡住紧接视频提交，再显式传 char_cooldown_sec=0.0 在新项目下运行 segment_57
            run_calls: list[list[str]] = []

            def _fake_run_gflow(_bin: str, argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                run_calls.append(list(argv))
                new_mp4.write_bytes(b"1" * 4096)
                return subprocess.CompletedProcess(
                    args=["gflow", *argv],
                    returncode=0,
                    stdout=json.dumps({"status": "ok", "media_id": "mid-new-57", "project_id": new_pid,
                                       "credits_used": 20.0, "quoted_credits": 0}),
                    stderr="",
                )

            with patch("flow_runner.find_gflow_bin", return_value=str(mock_bin)), \
                 patch("flow_runner._run_gflow", side_effect=_fake_run_gflow):
                rc_cooldown_blocked = cmd_run(
                    _base_ns(
                        batch_size=3, allow_large_batch=False, as_of_date=None, flow_tier="paid",
                        use_characters=False, max_credits_per_job=None, project_id="", project_name="",
                        wave=0, max_waves=1, segments="segment_57", limit=1, dry_run=False,
                        rebuild_plan=False, force=False, retry_uncertain=False, skip_credit_probe=True,
                        cooldown_min=0.0, cooldown_max=0.0, wave_rest_min=0.0, wave_rest_max=0.0, timeout=60,
                        allow_over_project_cap=False, rotate_every_segments=50, session_mode="cold",
                    )
                )
                self.assertEqual(rc_cooldown_blocked, EXIT_TRAFFIC_CAP)
                self.assertEqual(len(run_calls), 0)
                self.assertFalse(new_mp4.exists())

                rc_run = cmd_run(
                    _base_ns(
                        batch_size=3, allow_large_batch=False, as_of_date=None, flow_tier="paid",
                        use_characters=False, max_credits_per_job=None, project_id="", project_name="",
                        wave=0, max_waves=1, segments="segment_57", limit=1, dry_run=False,
                        rebuild_plan=False, force=False, retry_uncertain=False, skip_credit_probe=True,
                        cooldown_min=0.0, cooldown_max=0.0, wave_rest_min=0.0, wave_rest_max=0.0, timeout=60,
                        allow_over_project_cap=False, rotate_every_segments=50, char_cooldown_sec=0.0,
                        session_mode="cold",
                    )
                )
            self.assertEqual(rc_run, 0)
            self.assertEqual(len(run_calls), 1)
            self.assertEqual(run_calls[0].count("--ref"), 1)
            segment = json.loads((wk / "flow_run_state.json").read_text(encoding="utf-8"))["segments"]["segment_57"]
            self.assertEqual(segment["quoted_credits"], 0)
            self.assertEqual(segment["credits_used"], 0)
            self.assertIn("--reference-entity", run_calls[0])
            idx_after_run = json.loads((wk / "flow_project_index.json").read_text(encoding="utf-8"))
            self.assertEqual(idx_after_run["segment_projects"]["segment_57"]["project_id"], new_pid)
            self.assertEqual(idx_after_run["projects"][new_pid]["submitted_count"], 1)
            self.assertGreaterEqual(len(idx_after_run["uploads"]), 2)

            # 7) 跨项目 upscale 自动路由：segment_01 -> old_pid，segment_57 -> new_pid
            up_calls: list[list[str]] = []

            def _fake_up_gflow(_bin: str, argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                up_calls.append(list(argv))
                out_dir = Path(argv[argv.index("--out") + 1])
                self.assertIn("--json", argv)
                self.assertEqual(argv[argv.index("--browser-visibility") + 1], "headed")
                scale = argv[argv.index("--scale") + 1]
                output = out_dir / "videos" / "2026-12-01" / f"{argv[2]}_{scale}.mp4"
                output.parent.mkdir(parents=True)
                output.write_bytes(b"2" * 8192)
                stdout = json.dumps({"status": "ok", "media_id": argv[2], "scale": scale,
                                     "project_id": argv[argv.index("--project") + 1], "path": str(output)})
                return subprocess.CompletedProcess(args=["gflow", *argv], returncode=0, stdout=stdout, stderr="")

            fake_media_1080 = {
                "size_bytes": 8192,
                "width": 1080,
                "height": 1920,
                "duration_sec": 6.0,
                "has_video": True,
                "has_audio": True,
                "valid": True,
            }
            with patch("flow_runner.find_gflow_bin", return_value=str(mock_bin)), \
                 patch("flow_runner._run_gflow", side_effect=_fake_up_gflow), \
                 patch("flow_runner.time.sleep", return_value=None), \
                 patch("flow_runner._probe_video_media", return_value=fake_media_1080):
                rc_up = cmd_upscale(
                    _base_ns(
                        scale="1080p", batch_size=3, segments="segment_01,segment_57",
                        project_id="", dry_run=False, cooldown_min=0.0, cooldown_max=0.0, timeout=60,
                        char_cooldown_sec=0.0, session_mode="cold", skip_media_probe=False,
                    )
                )
            self.assertEqual(rc_up, 0)
            self.assertEqual(len(up_calls), 2)
            up_proj_by_mid = {
                call[2]: call[call.index("--project") + 1]
                for call in up_calls
            }
            self.assertEqual(up_proj_by_mid["mid-old-01"], old_pid)
            self.assertEqual(up_proj_by_mid["mid-new-57"], new_pid)

    def test_danger_filter_content_policy_classification(self) -> None:
        cat, msg = classify_gflow_failure(
            1,
            '{"error_detail": "Flow failed the generation (code 3): PUBLIC_ERROR_DANGER_FILTER"}',
            "A newer gflow-cli is available...",
        )
        self.assertEqual(cat, "CONTENT_POLICY")
        self.assertIn("安全过滤", msg)
        for token in ("danger_filter", "PUBLIC_ERROR_MINOR", "PUBLIC_ERROR_VIOLENCE"):
            c2, _ = classify_gflow_failure(1, f'{{"error_detail": "{token}"}}', "")
            self.assertEqual(c2, "CONTENT_POLICY", f"{token} 应归类为 CONTENT_POLICY")

    def test_cmd_run_failure_preserves_stdout_tail_and_console_output(self) -> None:
        import contextlib
        import io
        from argparse import Namespace
        from unittest.mock import patch
        from flow_runner import cmd_run
        from flow_traffic_guard import EXIT_CONTENT_POLICY

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wk = root / "中间文件" / "在制工作区" / "第01集"
            wk.mkdir(parents=True, exist_ok=True)
            f55 = _touch_png(root / "分集" / "第01集" / "首尾及关键帧" / "segment_55_镜头01_首帧.png")
            out_mp4 = wk / "原始生成视频" / "segment_55.mp4"
            plan_data = {
                "ok": True,
                "episode": "第01集",
                "project_root": str(root),
                "jobs": [
                    {
                        "segment_id": "segment_55",
                        "actionable": True,
                        "status": "READY",
                        "subcmd": "i2v",
                        "video_mode": "Frames",
                        "duration_sec": 4,
                        "model_alias": "veo-lite",
                        "est_credits": 10.0,
                        "out_file": str(out_mp4),
                        "wave_id": 19,
                        "gflow_args": ["video", "i2v", "calm scene", "-i", str(f55), "--project", "proj-1", "--json"],
                    }
                ],
            }
            (wk / "flow_run_plan.json").write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")
            ledger_path = str(Path(td) / "ledger.json")
            mock_bin = Path(td) / "mock_gflow.cmd"
            mock_bin.touch()
            ns = Namespace(
                gflow_bin=str(mock_bin), profile="fixture-account", daemon_state_file=str(Path(td) / "daemon_state.json"),
                ledger_path=ledger_path, min_gap_sec=0.0, max_per_hour=0, max_per_day=36,
                max_session_credits=120.0, max_daily_credits=600.0, min_remaining_credits=100.0,
                breaker_cooldown_sec=2700.0, max_recaptcha_10m=8, char_cooldown_sec=0.0,
                browser_engine="auto", project_root=str(root), episode="第01集",
                batch_size=3, allow_large_batch=False, as_of_date=None, flow_tier="paid",
                use_characters=False, max_credits_per_job=None, project_id="", project_name="",
                wave=0, max_waves=1, segments="segment_55", limit=1, dry_run=False,
                rebuild_plan=False, force=False, retry_uncertain=False, skip_credit_probe=True,
                cooldown_min=0.0, cooldown_max=0.0, wave_rest_min=0.0, wave_rest_max=0.0, timeout=60,
                allow_over_project_cap=False, rotate_every_segments=50, session_mode="cold",
            )

            stdout_json = '{"error_detail": "Flow failed the generation (code 3): PUBLIC_ERROR_DANGER_FILTER"}'
            stderr_hint = "A newer gflow-cli is available: 0.107.0"

            def _fake_fail(_bin: str, argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(args=[str(mock_bin), *argv], returncode=1, stdout=stdout_json, stderr=stderr_hint)

            err_buf = io.StringIO()
            with patch("flow_runner.find_gflow_bin", return_value=str(mock_bin)), \
                 patch("flow_runner._run_gflow", side_effect=_fake_fail), \
                 contextlib.redirect_stderr(err_buf):
                rc = cmd_run(ns)

            self.assertEqual(rc, EXIT_CONTENT_POLICY)
            console_err = err_buf.getvalue()
            self.assertIn("PUBLIC_ERROR_DANGER_FILTER", console_err)
            self.assertIn(stderr_hint, console_err)

            log_lines = [
                json.loads(line)
                for line in (wk / "flow_run_log.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            fail_events = [ev for ev in log_lines if ev.get("event") == "SUBMIT_FAIL"]
            self.assertEqual(len(fail_events), 1)
            self.assertEqual(fail_events[0]["category"], "CONTENT_POLICY")
            self.assertIn("PUBLIC_ERROR_DANGER_FILTER", fail_events[0]["stdout_tail"])
            self.assertIn(stderr_hint, fail_events[0]["stderr_tail"])

    def test_gflow_args_to_video_worker_payload_contract(self) -> None:
        from flow_runner import _gflow_args_to_video_worker_payload

        # 1) veo-lite 省略 --duration 时 payload["duration"] 必须为 None；Handles 死律无 end_image；upload_tokens == 1
        veo_args = [
            "video", "i2v", "Calm street scene in rain.",
            "-i", "/tmp/ref_start.png",
            "--aspect", "9:16", "--model", "veo-lite",
            "--count", "1", "--max-credits", "20",
            "--out-file", "/tmp/segment_01.mp4", "--json", "--project", "proj-veo-1",
        ]
        p_veo = _gflow_args_to_video_worker_payload("segment_01", veo_args, "/tmp", timeout_s=600.0, check_health=False)
        self.assertEqual(p_veo["mode"], "i2v")
        self.assertEqual(p_veo["model"], "veo-lite")
        self.assertIsNone(p_veo["duration"])
        self.assertIsNone(p_veo["end_image"])
        self.assertEqual(p_veo["start_image"], "/tmp/ref_start.png")
        self.assertEqual(p_veo["upload_tokens"], 1)
        self.assertFalse(p_veo["check_health"])

        # 2) r2v 保留 --reference-entity / --reference-entity-name 并准确累计 upload_tokens
        r2v_args = [
            "video", "r2v", "Scout runs past bridge.",
            "--ref", "/tmp/f1.png",
            "--ref", "/tmp/f2.png",
            "--reference-entity", "eid-01", "--reference-entity-name", "RoleScoutA",
            "--reference-entity", "eid-02", "--reference-entity-name", "RoleOfficerA",
            "--aspect", "9:16", "--model", "omni-1.2-flash", "--duration", "6",
            "--count", "1", "--max-credits", "40",
            "--out-file", "/tmp/segment_02.mp4", "--json", "--project", "proj-r2v-1",
        ]
        p_r2v = _gflow_args_to_video_worker_payload("segment_02", r2v_args, "/tmp", timeout_s=900.0, check_health=True)
        self.assertEqual(p_r2v["mode"], "r2v")
        self.assertEqual(p_r2v["duration"], 6)
        self.assertEqual(p_r2v["reference_images"], ["/tmp/f1.png", "/tmp/f2.png"])
        self.assertEqual(p_r2v["reference_entities"], ["eid-01", "eid-02"])
        self.assertEqual(p_r2v["reference_entity_names"], ["RoleScoutA", "RoleOfficerA"])
        self.assertEqual(p_r2v["upload_tokens"], 2)
        self.assertTrue(p_r2v["check_health"])

        # 3) 显式 -i + -e 计 2 upload_tokens；t2v 计 0 upload_tokens
        i2v_pair = _gflow_args_to_video_worker_payload(
            "segment_03",
            ["video", "i2v", "Transition.", "-i", "/tmp/a.png", "-e", "/tmp/b.png", "--model", "omni-1.2-flash", "--duration", "4"],
            "/tmp",
        )
        self.assertEqual(i2v_pair["upload_tokens"], 2)
        t2v_payload = _gflow_args_to_video_worker_payload(
            "segment_04",
            ["video", "t2v", "Empty sky.", "--model", "veo-lite"],
            "/tmp",
        )
        self.assertEqual(t2v_payload["upload_tokens"], 0)
        self.assertIsNone(t2v_payload["duration"])

    def test_video_warm_session_e2e_mock_ipc_wave(self) -> None:
        import contextlib
        import io
        from unittest.mock import patch
        from flow_runner import main as runner_main
        from flow_traffic_guard import TrafficGovernor, TrafficPolicy

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wk = root / "中间文件" / "在制工作区" / "第01集"
            raw_dir = wk / "原始生成视频"
            kf = root / "分集" / "第01集" / "首尾及关键帧"
            raw_dir.mkdir(parents=True, exist_ok=True)
            f1 = _touch_png(kf / "segment_01_镜头01_首帧.png")
            f2 = _touch_png(kf / "segment_02_镜头01_首帧.png")
            f3_a = _touch_png(kf / "segment_03_镜头01_首帧.png")
            f3_b = _touch_png(kf / "segment_03_参考图.png")
            for p, tag in ((f1, b"F1"), (f2, b"F2"), (f3_a, b"F3A"), (f3_b, b"F3B")):
                p.write_bytes(p.read_bytes() + tag)

            proj_id = "proj-warm-e2e-001"
            plan_data = {
                "ok": True,
                "episode": "第01集",
                "project_root": str(root),
                "jobs": [
                    {
                        "segment_id": "segment_01",
                        "actionable": True,
                        "status": "READY",
                        "subcmd": "i2v",
                        "video_mode": "Frames",
                        "duration_sec": 6,
                        "model_alias": "veo-lite",
                        "est_credits": 10.0,
                        "out_file": str(raw_dir / "segment_01.mp4"),
                        "wave_id": 1,
                        "gflow_args": [
                            "video", "i2v", "Scene 1 calm street.",
                            "-i", str(f1), "--aspect", "9:16", "--model", "veo-lite",
                            "--count", "1", "--max-credits", "20",
                            "--out-file", str(raw_dir / "segment_01.mp4"), "--json", "--project", proj_id,
                        ],
                    },
                    {
                        "segment_id": "segment_02",
                        "actionable": True,
                        "status": "READY",
                        "subcmd": "i2v",
                        "video_mode": "Frames",
                        "duration_sec": 6,
                        "model_alias": "omni-1.2-flash",
                        "est_credits": 20.0,
                        "out_file": str(raw_dir / "segment_02.mp4"),
                        "wave_id": 1,
                        "gflow_args": [
                            "video", "i2v", "Scene 2 lantern alley.",
                            "-i", str(f2), "--aspect", "9:16", "--model", "omni-1.2-flash", "--duration", "6",
                            "--count", "1", "--max-credits", "40",
                            "--out-file", str(raw_dir / "segment_02.mp4"), "--json", "--project", proj_id,
                        ],
                    },
                    {
                        "segment_id": "segment_03",
                        "actionable": True,
                        "status": "READY",
                        "subcmd": "r2v",
                        "video_mode": "Ingredients",
                        "duration_sec": 6,
                        "model_alias": "omni-1.2-flash",
                        "est_credits": 20.0,
                        "out_file": str(raw_dir / "segment_03.mp4"),
                        "wave_id": 1,
                        "gflow_args": [
                            "video", "r2v", "Scene 3 scout crosses bridge.",
                            "--ref", str(f3_a), "--ref", str(f3_b),
                            "--reference-entity", "eid-s3", "--reference-entity-name", "RoleScoutA",
                            "--aspect", "9:16", "--model", "omni-1.2-flash", "--duration", "6",
                            "--count", "1", "--max-credits", "40",
                            "--out-file", str(raw_dir / "segment_03.mp4"), "--json", "--project", proj_id,
                        ],
                    },
                ],
            }
            (wk / "flow_run_plan.json").write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")
            ledger_path = Path(td) / "ledger.json"
            lock_path = Path(td) / "test.lock"
            daemon_state = Path(td) / "daemon_state.json"

            out_buf = io.StringIO()
            with patch("flow_plan_builder.DEFAULT_GLOBAL_LOCK_PATH", lock_path), \
                 patch("flow_runner.time.sleep", return_value=None), \
                 contextlib.redirect_stdout(out_buf):
                rc = runner_main([
                    "run",
                    "--project-root", str(root),
                    "--episode", "第01集",
                    "--ledger-path", str(ledger_path),
                    "--daemon-state-file", str(daemon_state),
                    "--session-mode", "auto",
                    "--worker-mock-ipc",
                    "--skip-credit-probe",
                    "--min-gap-sec", "0",
                    "--cooldown-min", "0",
                    "--cooldown-max", "0",
                    "--char-cooldown-sec", "0",
                ])

            self.assertEqual(rc, 0)
            res_json = json.loads(out_buf.getvalue())
            self.assertTrue(res_json["ok"])
            self.assertEqual(res_json["session_mode"], "warm")
            self.assertEqual(res_json["completed_in_this_run"], ["segment_01", "segment_02", "segment_03"])

            state_data = json.loads((wk / "flow_run_state.json").read_text(encoding="utf-8"))
            for sid in ("segment_01", "segment_02", "segment_03"):
                seg = state_data["segments"][sid]
                self.assertEqual(seg["status"], "DONE")
                self.assertEqual(seg["media_id"], f"mock_video_media_{sid}")
                self.assertTrue(Path(seg["out_file"]).is_file())

            idx_data = json.loads((wk / "flow_project_index.json").read_text(encoding="utf-8"))
            self.assertEqual(idx_data["projects"][proj_id]["submitted_count"], 3)
            for sid in ("segment_01", "segment_02", "segment_03"):
                self.assertEqual(idx_data["segment_projects"][sid]["project_id"], proj_id)
                self.assertEqual(idx_data["segment_projects"][sid]["media_id"], f"mock_video_media_{sid}")

            gov = TrafficGovernor(ledger_path)
            summary = gov.summarize(TrafficPolicy())
            self.assertEqual(summary["chrome_launches_15m"], 1)
            self.assertEqual(summary["chrome_launches_day"], 1)
            self.assertEqual(summary["waf_window_submit_tokens"], 3)
            self.assertGreaterEqual(summary["waf_window_upload_tokens"], 3)
            self.assertEqual(summary["waf_window_upload_tokens"], 4)  # 1 + 1 + 2

            ledger_events = json.loads(ledger_path.read_text(encoding="utf-8"))["events"]
            self.assertEqual([ev["session_mode"] for ev in ledger_events], ["warm_init", "warm_init", "warm_reused", "warm_reused"])
            self.assertEqual([ev["chrome_launch"] for ev in ledger_events], [True, True, False, False])

            log_lines = [
                json.loads(line)
                for line in (wk / "flow_run_log.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            done_modes = [ev.get("session_mode") for ev in log_lines if ev.get("event") == "SUBMIT_DONE"]
            self.assertEqual(done_modes, ["warm_init", "warm_reused", "warm_reused"])

    def test_video_warm_session_waf_danger_and_download_error_handling(self) -> None:
        import contextlib
        import io
        from unittest.mock import patch
        from flow_runner import VideoWarmSessionClient, main as runner_main
        from flow_traffic_guard import EXIT_AUTH_OR_CAPTCHA, EXIT_CONTENT_POLICY, EXIT_UNCERTAIN_IN_FLIGHT, TrafficGovernor, TrafficPolicy

        worker_script = SCRIPT_DIR / "flow_video_worker.py"

        def _run_single_behavior(behavior: str, extra_check=None) -> tuple[int, Path, Path]:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                wk = root / "中间文件" / "在制工作区" / "第01集"
                raw_dir = wk / "原始生成视频"
                kf = root / "分集" / "第01集" / "首尾及关键帧"
                raw_dir.mkdir(parents=True, exist_ok=True)
                f1 = _touch_png(kf / "segment_01_镜头01_首帧.png")
                out_mp4 = raw_dir / "segment_01.mp4"
                plan_data = {
                    "ok": True,
                    "episode": "第01集",
                    "project_root": str(root),
                    "jobs": [
                        {
                            "segment_id": "segment_01",
                            "actionable": True,
                            "status": "READY",
                            "subcmd": "i2v",
                            "video_mode": "Frames",
                            "duration_sec": 6,
                            "model_alias": "veo-lite",
                            "est_credits": 10.0,
                            "out_file": str(out_mp4),
                            "wave_id": 1,
                            "mock_behavior": behavior,
                            "gflow_args": [
                                "video", "i2v", "Calm street scene.",
                                "-i", str(f1), "--aspect", "9:16", "--model", "veo-lite",
                                "--out-file", str(out_mp4), "--json", "--project", "proj-err-1",
                            ],
                        }
                    ],
                }
                (wk / "flow_run_plan.json").write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")
                ledger_path = Path(td) / "ledger.json"
                lock_path = Path(td) / "test.lock"
                daemon_state = Path(td) / "daemon_state.json"

                err_buf = io.StringIO()
                orig_gen = VideoWarmSessionClient.generate_video
                call_count = {"n": 0}

                def _counting_gen(self_c, payload, timeout=900.0):
                    call_count["n"] += 1
                    return orig_gen(self_c, payload, timeout=timeout)

                with patch("flow_plan_builder.DEFAULT_GLOBAL_LOCK_PATH", lock_path), \
                     patch("flow_runner.time.sleep", return_value=None), \
                     patch.object(VideoWarmSessionClient, "generate_video", _counting_gen), \
                     contextlib.redirect_stderr(err_buf):
                    rc = runner_main([
                        "run",
                        "--project-root", str(root),
                        "--episode", "第01集",
                        "--ledger-path", str(ledger_path),
                        "--daemon-state-file", str(daemon_state),
                        "--session-mode", "auto",
                        "--worker-mock-ipc",
                        "--skip-credit-probe",
                        "--min-gap-sec", "0",
                        "--cooldown-min", "0",
                        "--cooldown-max", "0",
                        "--char-cooldown-sec", "0",
                    ])

                self.assertEqual(call_count["n"], 1, f"{behavior} 必须严格零自动重试")
                if extra_check is not None:
                    extra_check(rc, wk, ledger_path)
                return rc, wk, ledger_path

        # 1) waf (exit=10) -> 锁定人工熔断，返回 43 (EXIT_AUTH_OR_CAPTCHA) 且零重试
        def _check_waf(rc: int, wk: Path, ledger_path: Path) -> None:
            self.assertEqual(rc, EXIT_AUTH_OR_CAPTCHA)
            gov = TrafficGovernor(ledger_path)
            s = gov.summarize(TrafficPolicy())
            self.assertTrue(s["breaker_open"])
            self.assertTrue(s["breaker_requires_manual_reset"])
            self.assertTrue(s["recent_waf_recovery"])
            st = json.loads((wk / "flow_run_state.json").read_text(encoding="utf-8"))
            self.assertEqual(st["segments"]["segment_01"]["category"], "AUTH_OR_CAPTCHA")
            self.assertEqual(st["segments"]["segment_01"]["session_mode"], "warm_init")

        _run_single_behavior("waf", _check_waf)

        # 2) failed_status (PUBLIC_ERROR_DANGER_FILTER) -> 返回 47 (EXIT_CONTENT_POLICY)
        def _check_danger(rc: int, wk: Path, _ledger_path: Path) -> None:
            self.assertEqual(rc, EXIT_CONTENT_POLICY)
            st = json.loads((wk / "flow_run_state.json").read_text(encoding="utf-8"))
            self.assertEqual(st["segments"]["segment_01"]["category"], "CONTENT_POLICY")

        _run_single_behavior("failed_status", _check_danger)

        # 3) media_download_error (exit=6) -> 完整保留 media_id 到 flow_run_state.json 与 flow_run_log.jsonl
        def _check_dl(rc: int, wk: Path, _ledger_path: Path) -> None:
            self.assertEqual(rc, EXIT_UNCERTAIN_IN_FLIGHT)
            st = json.loads((wk / "flow_run_state.json").read_text(encoding="utf-8"))
            seg_st = st["segments"]["segment_01"]
            self.assertEqual(seg_st["exit_code"], 6)
            self.assertEqual(seg_st["status"], "IN_FLIGHT_UNCERTAIN")
            self.assertEqual(seg_st["media_id"], "mock_video_media_segment_01")
            log_lines = [
                json.loads(line)
                for line in (wk / "flow_run_log.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            fail_evs = [ev for ev in log_lines if ev.get("event") == "SUBMIT_FAIL"]
            self.assertEqual(len(fail_evs), 1)
            self.assertEqual(fail_evs[0]["media_id"], "mock_video_media_segment_01")
            self.assertEqual(fail_evs[0]["exit_code"], 6)

        _run_single_behavior("media_download_error", _check_dl)

        # 4) VideoWarmSessionClient 直接单元测试：calls_sent 计数与 pre_submit_error (request_sent=False)
        with tempfile.TemporaryDirectory() as td:
            with VideoWarmSessionClient(sys.executable, worker_script, out_dir=td, mock_ipc=True) as client:
                r1 = client.generate_video({"job_id": "s1", "mode": "t2v", "prompt": "hi", "mock_behavior": "pre_submit_error"})
                self.assertFalse(r1["ok"])
                self.assertEqual(r1["exit_code"], 11)
                self.assertFalse(r1["request_sent"])
                self.assertEqual(client.calls_sent, 1)

    def test_daemon_lifecycle_and_cross_wave_reuse_no_chrome_relaunch(self) -> None:
        import contextlib
        import io
        from unittest.mock import patch
        from flow_runner import main as runner_main, probe_video_daemon, stop_video_daemon
        from flow_traffic_guard import TrafficGovernor, TrafficPolicy

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wk = root / "中间文件" / "在制工作区" / "第01集"
            raw_dir = wk / "原始生成视频"
            kf = root / "分集" / "第01集" / "首尾及关键帧"
            raw_dir.mkdir(parents=True, exist_ok=True)
            f1 = _touch_png(kf / "segment_01_镜头01_首帧.png")
            f2 = _touch_png(kf / "segment_02_镜头01_首帧.png")
            f3 = _touch_png(kf / "segment_03_镜头01_首帧.png")
            for p, tag in ((f1, b"D1"), (f2, b"D2"), (f3, b"D3")):
                p.write_bytes(p.read_bytes() + tag)

            proj_id = "proj-daemon-e2e-001"
            plan_data = {
                "ok": True,
                "episode": "第01集",
                "project_root": str(root),
                "jobs": [
                    {
                        "segment_id": "segment_01",
                        "actionable": True,
                        "status": "READY",
                        "subcmd": "i2v",
                        "video_mode": "Frames",
                        "duration_sec": 6,
                        "model_alias": "veo-lite",
                        "est_credits": 10.0,
                        "out_file": str(raw_dir / "segment_01.mp4"),
                        "wave_id": 1,
                        "gflow_args": [
                            "video", "i2v", "Wave 1 shot 1.",
                            "-i", str(f1), "--aspect", "9:16", "--model", "veo-lite",
                            "--out-file", str(raw_dir / "segment_01.mp4"), "--json", "--project", proj_id,
                        ],
                    },
                    {
                        "segment_id": "segment_02",
                        "actionable": True,
                        "status": "READY",
                        "subcmd": "i2v",
                        "video_mode": "Frames",
                        "duration_sec": 6,
                        "model_alias": "omni-1.2-flash",
                        "est_credits": 20.0,
                        "out_file": str(raw_dir / "segment_02.mp4"),
                        "wave_id": 2,
                        "gflow_args": [
                            "video", "i2v", "Wave 2 shot 2.",
                            "-i", str(f2), "--aspect", "9:16", "--model", "omni-1.2-flash", "--duration", "6",
                            "--out-file", str(raw_dir / "segment_02.mp4"), "--json", "--project", proj_id,
                        ],
                    },
                    {
                        "segment_id": "segment_03",
                        "actionable": True,
                        "status": "READY",
                        "subcmd": "i2v",
                        "video_mode": "Frames",
                        "duration_sec": 6,
                        "model_alias": "omni-1.2-flash",
                        "est_credits": 20.0,
                        "out_file": str(raw_dir / "segment_03.mp4"),
                        "wave_id": 2,
                        "gflow_args": [
                            "video", "i2v", "Wave 2 shot 3.",
                            "-i", str(f3), "--aspect", "9:16", "--model", "omni-1.2-flash", "--duration", "6",
                            "--out-file", str(raw_dir / "segment_03.mp4"), "--json", "--project", proj_id,
                        ],
                    },
                ],
            }
            (wk / "flow_run_plan.json").write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")
            ledger_path = Path(td) / "ledger.json"
            lock_path = Path(td) / "test.lock"
            daemon_state = Path(td) / "daemon_state.json"

            try:
                # 1) daemon start
                buf_start = io.StringIO()
                with contextlib.redirect_stdout(buf_start):
                    rc_start = runner_main([
                        "daemon", "start", "--ledger-path", str(ledger_path),
                        "--profile", "mock_prof",
                        "--daemon-state-file", str(daemon_state),
                        "--out-dir", str(raw_dir), "--engine", "playwright",
                        "--worker-mock-ipc",
                    ])
                self.assertEqual(rc_start, 0)
                start_json = json.loads(buf_start.getvalue())
                self.assertTrue(start_json["ok"])
                self.assertTrue(start_json["alive"])
                self.assertTrue(start_json["healthy"])
                self.assertEqual(start_json["jobs_run"], 0)
                self.assertTrue(daemon_state.is_file())

                # 2) daemon status
                buf_st0 = io.StringIO()
                with contextlib.redirect_stdout(buf_st0):
                    rc_st0 = runner_main([
                        "daemon", "status", "--ledger-path", str(ledger_path),
                        "--profile", "mock_prof",
                        "--daemon-state-file", str(daemon_state),
                    ])
                self.assertEqual(rc_st0, 0)
                st0_json = json.loads(buf_st0.getvalue())
                self.assertTrue(st0_json["alive"])
                self.assertTrue(st0_json["healthy"])
                self.assertEqual(st0_json["jobs_run"], 0)

                # 3) 第 1 次独立调用 cmd_run（--session-mode auto 自动附着！跑 Wave 1 共 1 条）
                buf_w1 = io.StringIO()
                with patch("flow_plan_builder.DEFAULT_GLOBAL_LOCK_PATH", lock_path), \
                     patch("flow_runner.time.sleep", return_value=None), \
                     contextlib.redirect_stdout(buf_w1):
                    rc_w1 = runner_main([
                        "run",
                        "--project-root", str(root),
                        "--episode", "第01集",
                        "--profile", "mock_prof",
                        "--ledger-path", str(ledger_path),
                        "--daemon-state-file", str(daemon_state),
                        "--wave", "1",
                        "--session-mode", "auto",
                        "--worker-mock-ipc",
                        "--skip-credit-probe",
                        "--min-gap-sec", "0",
                        "--cooldown-min", "0",
                        "--cooldown-max", "0",
                        "--char-cooldown-sec", "0",
                    ])
                self.assertEqual(rc_w1, 0)
                w1_json = json.loads(buf_w1.getvalue())
                self.assertEqual(w1_json["session_mode"], "daemon")
                self.assertEqual(w1_json["completed_in_this_run"], ["segment_01"])

                state_w1 = json.loads((wk / "flow_run_state.json").read_text(encoding="utf-8"))
                self.assertEqual(state_w1["segments"]["segment_01"]["session_mode"], "daemon_reused")
                probe_after_w1 = probe_video_daemon(daemon_state, check_health=True, governor=TrafficGovernor(ledger_path))
                self.assertIsNotNone(probe_after_w1)
                self.assertTrue(probe_after_w1["alive"])
                self.assertEqual(probe_after_w1["jobs_run"], 1)

                # 4) 第 2 次独立调用 cmd_run（--session-mode auto 再次自动附着！跑 Wave 2 共 2 条）
                buf_w2 = io.StringIO()
                with patch("flow_plan_builder.DEFAULT_GLOBAL_LOCK_PATH", lock_path), \
                     patch("flow_runner.time.sleep", return_value=None), \
                     contextlib.redirect_stdout(buf_w2):
                    rc_w2 = runner_main([
                        "run",
                        "--project-root", str(root),
                        "--episode", "第01集",
                        "--profile", "mock_prof",
                        "--ledger-path", str(ledger_path),
                        "--daemon-state-file", str(daemon_state),
                        "--wave", "2",
                        "--session-mode", "auto",
                        "--worker-mock-ipc",
                        "--skip-credit-probe",
                        "--min-gap-sec", "0",
                        "--cooldown-min", "0",
                        "--cooldown-max", "0",
                        "--char-cooldown-sec", "0",
                    ])
                self.assertEqual(rc_w2, 0)
                w2_json = json.loads(buf_w2.getvalue())
                self.assertEqual(w2_json["session_mode"], "daemon")
                self.assertEqual(w2_json["completed_in_this_run"], ["segment_02", "segment_03"])

                state_w2 = json.loads((wk / "flow_run_state.json").read_text(encoding="utf-8"))
                self.assertEqual(state_w2["segments"]["segment_02"]["session_mode"], "daemon_reused")
                self.assertEqual(state_w2["segments"]["segment_03"]["session_mode"], "daemon_reused")

                ledger_events = json.loads(ledger_path.read_text(encoding="utf-8"))["events"]
                self.assertEqual([ev["session_mode"] for ev in ledger_events], ["daemon_init", "daemon_reused", "daemon_reused", "daemon_reused"])
                self.assertEqual([ev["chrome_launch"] for ev in ledger_events], [True, False, False, False])
                summary = TrafficGovernor(ledger_path).summarize(TrafficPolicy())
                self.assertEqual(summary["chrome_launches_day"], 1)

                probe_after_w2 = probe_video_daemon(daemon_state, check_health=True, governor=TrafficGovernor(ledger_path))
                self.assertIsNotNone(probe_after_w2)
                self.assertTrue(probe_after_w2["alive"])
                self.assertEqual(probe_after_w2["jobs_run"], 3)

                from flow_image_runner import main as image_main

                image_work = root / "images_work"
                image_jobs = root / "images_jobs.json"
                image_jobs.write_text(json.dumps({"jobs": [{"job_id": "cross", "prompt": "shared", "count": 1}]}), encoding="utf-8")
                shared = [
                    "--profile", "mock_prof", "--ledger-path", str(ledger_path),
                    "--daemon-state-file", str(daemon_state),
                    "--worker-mock-ipc", "--min-gap-sec", "0", "--max-chrome-launches-15m", "1",
                    "--max-recaptcha-10m", "10",
                ]
                image_flags = [*shared, "--work-dir", str(image_work), "--no-sleep"]
                video_flags = [*shared, "--project-root", str(root), "--episode", "第01集"]
                with patch("flow_runner._run_gflow", side_effect=AssertionError("cold subprocess")), \
                     patch("flow_image_runner._run_gflow", side_effect=AssertionError("cold subprocess")), \
                     contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(image_main(["plan", "--work-dir", str(image_work), "--jobs-file", str(image_jobs)]), 0)
                    self.assertEqual(image_main(["run", *image_flags]), 42)
                    self.assertEqual(image_main(["run", *image_flags, "--cross-modal-cooldown-sec", "0"]), 0)
                    self.assertEqual(image_main(["upscale", *image_flags, "--cross-modal-cooldown-sec", "0", "--scale", "2k"]), 0)

                    self.assertEqual(runner_main([
                        "upscale", *video_flags, "--segments", "segment_01", "--cross-modal-cooldown-sec", "0",
                        "--upscale-post-video-cooldown", "0", "--skip-media-probe",
                    ]), 0)

                    portraits = [_touch_png(root / "a.png"), _touch_png(root / "b.png")]
                    manifest = wk / "第三棒_视频推流投喂总表.json"
                    manifest.write_text(json.dumps({"flow_character_cards": [
                        {"role_id": f"RolePerson{i}", "portrait_png": str(portrait)}
                        for i, portrait in enumerate(portraits)
                    ]}), encoding="utf-8")
                    self.assertEqual(runner_main(["setup-characters", *video_flags]), 0)

                final = probe_video_daemon(daemon_state, governor=TrafficGovernor(ledger_path))
                self.assertEqual((final["pid"], final["jobs_run"]), (start_json["pid"], 8))
                traffic = TrafficGovernor(ledger_path).summarize(TrafficPolicy())
                self.assertEqual((traffic["all_modal_day_count"], traffic["chrome_launches_day"]), (6, 1))
                self.assertGreater(traffic["char_cooldown_remaining_sec"], 0)
                events = TrafficGovernor(ledger_path).load()["events"]
                self.assertEqual([e["session_mode"] for e in events if e["action"] == "character"], ["daemon_reused"] * 2)

                # 5) daemon stop
                buf_stop = io.StringIO()
                with contextlib.redirect_stdout(buf_stop):
                    rc_stop = runner_main([
                        "daemon", "stop", "--ledger-path", str(ledger_path),
                        "--profile", "mock_prof",
                        "--daemon-state-file", str(daemon_state),
                    ])
                self.assertEqual(rc_stop, 0)
                stop_json = json.loads(buf_stop.getvalue())
                self.assertTrue(stop_json["stopped"])
                self.assertFalse(daemon_state.exists())
                self.assertIsNone(probe_video_daemon(daemon_state, check_health=False))
            finally:
                stop_video_daemon(daemon_state, timeout_sec=5.0)

    def test_daemon_auto_stops_on_waf_403_but_stays_open_on_danger_filter(self) -> None:
        import contextlib
        import io
        from unittest.mock import patch
        from flow_runner import main as runner_main, probe_video_daemon, stop_video_daemon
        from flow_traffic_guard import EXIT_AUTH_OR_CAPTCHA, EXIT_CONTENT_POLICY, TrafficGovernor

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wk = root / "中间文件" / "在制工作区" / "第01集"
            raw_dir = wk / "原始生成视频"
            kf = root / "分集" / "第01集" / "首尾及关键帧"
            raw_dir.mkdir(parents=True, exist_ok=True)
            f1 = _touch_png(kf / "segment_01_镜头01_首帧.png")
            f2 = _touch_png(kf / "segment_02_镜头01_首帧.png")

            plan_data = {
                "ok": True,
                "episode": "第01集",
                "project_root": str(root),
                "jobs": [
                    {
                        "segment_id": "segment_01",
                        "actionable": True,
                        "status": "READY",
                        "subcmd": "i2v",
                        "video_mode": "Frames",
                        "duration_sec": 6,
                        "model_alias": "veo-lite",
                        "est_credits": 10.0,
                        "out_file": str(raw_dir / "segment_01.mp4"),
                        "wave_id": 1,
                        "mock_behavior": "failed_status",
                        "gflow_args": [
                            "video", "i2v", "Scene 1 danger.",
                            "-i", str(f1), "--aspect", "9:16", "--model", "veo-lite",
                            "--out-file", str(raw_dir / "segment_01.mp4"), "--json", "--project", "proj-err-d",
                        ],
                    },
                    {
                        "segment_id": "segment_02",
                        "actionable": True,
                        "status": "READY",
                        "subcmd": "i2v",
                        "video_mode": "Frames",
                        "duration_sec": 6,
                        "model_alias": "veo-lite",
                        "est_credits": 10.0,
                        "out_file": str(raw_dir / "segment_02.mp4"),
                        "wave_id": 2,
                        "mock_behavior": "waf",
                        "gflow_args": [
                            "video", "i2v", "Scene 2 waf.",
                            "-i", str(f2), "--aspect", "9:16", "--model", "veo-lite",
                            "--out-file", str(raw_dir / "segment_02.mp4"), "--json", "--project", "proj-err-d",
                        ],
                    },
                ],
            }
            (wk / "flow_run_plan.json").write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")
            ledger_path = Path(td) / "ledger.json"
            lock_path = Path(td) / "test.lock"
            daemon_state = Path(td) / "daemon_err_state.json"

            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    rc_start = runner_main([
                        "daemon", "start", "--ledger-path", str(ledger_path),
                        "--profile", "mock_err_prof",
                        "--daemon-state-file", str(daemon_state),
                        "--out-dir", str(raw_dir),
                        "--worker-mock-ipc",
                    ])
                self.assertEqual(rc_start, 0)

                # 1) PUBLIC_ERROR_DANGER_FILTER (47) -> daemon 保持打开不关窗
                with patch("flow_plan_builder.DEFAULT_GLOBAL_LOCK_PATH", lock_path), \
                     patch("flow_runner.time.sleep", return_value=None), \
                     contextlib.redirect_stderr(io.StringIO()):
                    rc_danger = runner_main([
                        "run",
                        "--project-root", str(root),
                        "--episode", "第01集",
                        "--profile", "mock_err_prof",
                        "--ledger-path", str(ledger_path),
                        "--daemon-state-file", str(daemon_state),
                        "--segments", "segment_01",
                        "--session-mode", "auto",
                        "--worker-mock-ipc",
                        "--skip-credit-probe",
                        "--min-gap-sec", "0",
                        "--cooldown-min", "0",
                        "--cooldown-max", "0",
                        "--char-cooldown-sec", "0",
                    ])
                self.assertEqual(rc_danger, EXIT_CONTENT_POLICY)
                probe_mid = probe_video_daemon(daemon_state, check_health=True, governor=TrafficGovernor(ledger_path))
                self.assertIsNotNone(probe_mid, "遇 PUBLIC_ERROR_DANGER_FILTER 时常驻 daemon 必须保持打开不关窗")
                self.assertTrue(probe_mid["alive"])
                self.assertEqual(probe_mid["jobs_run"], 1)

                # 2) WAF 403 (exit 10 -> 43) -> cmd_run 自动 force_stop=True 关掉 daemon
                with patch("flow_plan_builder.DEFAULT_GLOBAL_LOCK_PATH", lock_path), \
                     patch("flow_runner.time.sleep", return_value=None), \
                     contextlib.redirect_stderr(io.StringIO()):
                    rc_waf = runner_main([
                        "run",
                        "--project-root", str(root),
                        "--episode", "第01集",
                        "--profile", "mock_err_prof",
                        "--ledger-path", str(ledger_path),
                        "--daemon-state-file", str(daemon_state),
                        "--segments", "segment_02",
                        "--session-mode", "auto",
                        "--worker-mock-ipc",
                        "--skip-credit-probe",
                        "--min-gap-sec", "0",
                        "--cooldown-min", "0",
                        "--cooldown-max", "0",
                        "--char-cooldown-sec", "0",
                    ])
                self.assertEqual(rc_waf, EXIT_AUTH_OR_CAPTCHA)
                self.assertFalse(daemon_state.exists(), "遇 WAF 403 时必须 force_stop 关闭常驻 daemon 并清理 state 文件")
                self.assertIsNone(probe_video_daemon(daemon_state, check_health=False))
            finally:
                stop_video_daemon(daemon_state, timeout_sec=5.0)

    def test_about_blank_health_check_helper(self) -> None:
        import asyncio
        import inspect
        import flow_video_worker

        check_fn = getattr(flow_video_worker, "_check_client_alive", None)
        self.assertIsNotNone(check_fn, "flow_video_worker 必须导出 _check_client_alive 辅助函数")

        class _MockPage:
            def __init__(self, href: str, closed: bool = False) -> None:
                self.url = href
                self._href = href
                self._closed = closed

            def is_closed(self) -> bool:
                return self._closed

            async def evaluate(self, _expr: str) -> str:
                if self._closed:
                    raise RuntimeError("Target page, context or browser has been closed")
                return self._href

        class _MockClient:
            def __init__(self, page: _MockPage) -> None:
                self.page = page

        def _run_check(client: _MockClient) -> bool:
            res = check_fn(client)
            if inspect.isawaitable(res):
                res = asyncio.run(res)
            if isinstance(res, dict):
                return bool(res.get("healthy"))
            if isinstance(res, tuple):
                return bool(res[0])
            return bool(res)

        self.assertTrue(_run_check(_MockClient(_MockPage("about:blank", closed=False))))
        self.assertTrue(_run_check(_MockClient(_MockPage("https://flow.google.com/project/abc", closed=False))))
        self.assertFalse(_run_check(_MockClient(_MockPage("about:blank", closed=True))))


class TestFlowHardeningRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._lock_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._lock_tmp.cleanup)
        lock_patch = patch(
            "flow_plan_builder.DEFAULT_GLOBAL_LOCK_PATH",
            Path(self._lock_tmp.name) / "test_single_flight.lock",
        )
        lock_patch.start()
        self.addCleanup(lock_patch.stop)
    def test_p0_ui_selector_drift_exit23_zero_waf_and_worker_request_sent_false(self) -> None:
        import contextlib
        import inspect
        import io
        from unittest.mock import patch
        import flow_video_worker
        from flow_runner import main as runner_main
        from flow_traffic_guard import (
            LOCAL_PRE_SUBMIT_EXIT_CODES,
            TrafficGovernor,
            TrafficPolicy,
            is_local_pre_submit_failure,
        )

        self.assertIn(23, LOCAL_PRE_SUBMIT_EXIT_CODES)
        self.assertTrue(is_local_pre_submit_failure(23, None))
        self.assertTrue(is_local_pre_submit_failure(23, False))

        class UiSelectorDriftError(Exception):
            charged = "no"

        worker_src = inspect.getsource(flow_video_worker._load_gflow_runtime)
        self.assertIn("UiSelectorDriftError", worker_src)
        fake_rt = {
            "pre_submit_error_types": (UiSelectorDriftError,),
            "post_submit_override_types": (),
        }
        self.assertFalse(flow_video_worker._determine_request_sent(UiSelectorDriftError("selector drift"), fake_rt))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wk = root / "中间文件" / "在制工作区" / "第01集"
            raw_dir = wk / "原始生成视频"
            kf = root / "分集" / "第01集" / "首尾及关键帧"
            raw_dir.mkdir(parents=True, exist_ok=True)
            f1 = _touch_png(kf / "segment_01_镜头01_首帧.png")
            out_mp4 = raw_dir / "segment_01.mp4"
            plan_data = {
                "ok": True,
                "episode": "第01集",
                "project_root": str(root),
                "jobs": [
                    {
                        "segment_id": "segment_01",
                        "actionable": True,
                        "status": "READY",
                        "subcmd": "i2v",
                        "video_mode": "Frames",
                        "duration_sec": 6,
                        "model_alias": "veo-lite",
                        "est_credits": 10.0,
                        "out_file": str(out_mp4),
                        "wave_id": 1,
                        "gflow_args": [
                            "video", "i2v", "Calm scene.",
                            "-i", str(f1), "--aspect", "9:16", "--model", "veo-lite",
                            "--out-file", str(out_mp4), "--json", "--project", "proj-23",
                        ],
                    }
                ],
            }
            (wk / "flow_run_plan.json").write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")
            ledger_path = Path(td) / "ledger.json"
            lock_path = Path(td) / "test.lock"
            daemon_state = Path(td) / "daemon_state.json"

            fake_drift_res = {
                "ok": False,
                "exit_code": 23,
                "job_id": "segment_01",
                "error_type": "UiSelectorDriftError",
                "stderr": "UiSelectorDriftError: button not found",
                "charged": "no",
                "request_sent": False,
                "session_dead": False,
            }
            with patch("flow_plan_builder.DEFAULT_GLOBAL_LOCK_PATH", lock_path), \
                 patch("flow_runner.time.sleep", return_value=None), \
                 patch("flow_runner.VideoWarmSessionClient.generate_video", return_value=fake_drift_res), \
                 contextlib.redirect_stderr(io.StringIO()):
                rc = runner_main([
                    "run",
                    "--project-root", str(root),
                    "--episode", "第01集",
                    "--ledger-path", str(ledger_path),
                    "--daemon-state-file", str(daemon_state),
                    "--session-mode", "warm",
                    "--worker-mock-ipc",
                    "--skip-credit-probe",
                    "--min-gap-sec", "0",
                    "--cooldown-min", "0",
                    "--cooldown-max", "0",
                    "--char-cooldown-sec", "0",
                ])
            self.assertEqual(rc, 23)
            gov = TrafficGovernor(ledger_path)
            summary = gov.summarize(TrafficPolicy())
            self.assertEqual(summary["waf_window_tokens"], 0)
            self.assertEqual(summary["waf_window_submit_tokens"], 0)
            self.assertEqual(summary["waf_window_upload_tokens"], 0)
            self.assertEqual(summary["hour_count"], 0)

    def test_p1_image_filtered_content_policy_and_sha256_repeat_breaker_reset(self) -> None:
        import time
        from flow_traffic_guard import EXIT_CONTENT_POLICY, EXIT_OK, TrafficGovernor, TrafficPolicy

        cat, msg = classify_gflow_failure(1, "", "API failed: PUBLIC_ERROR_IMAGE_FILTERED")
        self.assertEqual(cat, "CONTENT_POLICY")
        self.assertIn("安全过滤", msg)

        with tempfile.TemporaryDirectory() as td:
            ledger_path = Path(td) / "ledger.json"
            gov = TrafficGovernor(ledger_path)
            pol = TrafficPolicy(min_gap_sec=0.0, character_setup_cooldown_sec=0.0)
            img_sha = "a" * 64

            gov.record_event(
                "i2v", "第01集", "segment_01", 0.0, "CONTENT_POLICY", 47,
                recaptcha_tokens=1, input_image_hashes=[img_sha],
            )
            gov.record_event(
                "i2v", "第01集", "segment_02", 0.0, "CONTENT_POLICY", 47,
                recaptcha_tokens=1, input_image_hashes=[img_sha],
            )

            ts_check = time.time() + 1.0
            ok_blk, _, reason_blk, rc_blk = gov.check_pre_submit(
                10.0, 0.0, pol, current_ts=ts_check, action="i2v", input_image_hashes=[img_sha]
            )
            self.assertFalse(ok_blk)
            self.assertEqual(rc_blk, EXIT_CONTENT_POLICY)
            self.assertIn(img_sha[:12], reason_blk)

            time.sleep(0.02)
            gov.reset_breaker()
            ts_after = time.time() + 1.0
            ok_clr, _, reason_clr, rc_clr = gov.check_pre_submit(
                10.0, 0.0, pol, current_ts=ts_after, action="i2v", input_image_hashes=[img_sha]
            )
            self.assertTrue(ok_clr, reason_clr)
            self.assertEqual(rc_clr, EXIT_OK)

    def test_p1_video_check_pre_submit_peak_r2v_and_upscale_cooldown(self) -> None:
        from datetime import datetime, timezone
        from flow_traffic_guard import EXIT_OK, EXIT_TRAFFIC_CAP, TrafficGovernor, TrafficPolicy

        with tempfile.TemporaryDirectory() as td:
            ledger_path = Path(td) / "ledger.json"
            gov = TrafficGovernor(ledger_path)

            peak_ts = datetime(2026, 11, 27, 15, 0, 0, tzinfo=timezone.utc).timestamp()
            pol_block_peak = TrafficPolicy(block_peak_hours=True)
            ok_pk, _, reason_pk, rc_pk = gov.check_pre_submit(10.0, 0.0, pol_block_peak, current_ts=peak_ts, action="i2v")
            self.assertFalse(ok_pk)
            self.assertEqual(rc_pk, EXIT_TRAFFIC_CAP)
            self.assertIn("高峰期", reason_pk)

            # V2 默认 apply_peak_slowdown=False：付费号 UTC 14-17 不压缩 eff_waf_cap 与间隔
            s_peak = gov.summarize(TrafficPolicy(), current_ts=peak_ts)
            self.assertTrue(s_peak["is_peak_hours"])
            self.assertFalse(s_peak["apply_peak_slowdown"])
            self.assertEqual(s_peak["effective_max_recaptcha_per_window"], 8)
            self.assertEqual(s_peak["effective_min_gap_sec"], 35.0)

            s_peak_slow = gov.summarize(TrafficPolicy(apply_peak_slowdown=True), current_ts=peak_ts)
            self.assertTrue(s_peak_slow["is_peak_hours"])
            self.assertTrue(s_peak_slow["apply_peak_slowdown"])
            self.assertEqual(s_peak_slow["effective_max_recaptcha_per_window"], 6)

            base_ts = datetime(2026, 11, 27, 6, 0, 0, tzinfo=timezone.utc).timestamp()
            ledger_path.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "events": [
                            {
                                "ts": base_ts - 40.0,
                                "submit_start_ts": base_ts - 40.0,
                                "action": "i2v",
                                "episode": "第01集",
                                "segment": "segment_01",
                                "credits": 10.0,
                                "outcome": "OK",
                                "exit_code": 0,
                                "recaptcha_tokens": 1,
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            pol = TrafficPolicy(
                min_gap_sec=35.0,
                video_s2s_gap_sec=0.0,
                video_finish_floor_sec=0.0,
                r2v_extra_gap_sec=30.0,
                upscale_after_video_cooldown_sec=900.0,
            )
            ok_i2v, wait_i2v, _, rc_i2v = gov.check_pre_submit(10.0, 0.0, pol, current_ts=base_ts, action="i2v")
            self.assertTrue(ok_i2v)
            self.assertEqual(rc_i2v, EXIT_OK)
            self.assertEqual(wait_i2v, 0.0)

            ok_r2v, wait_r2v, _, rc_r2v = gov.check_pre_submit(20.0, 0.0, pol, current_ts=base_ts, action="r2v")
            self.assertTrue(ok_r2v)
            self.assertEqual(rc_r2v, EXIT_OK)
            self.assertAlmostEqual(wait_r2v, 25.0, places=1)

            # 视频 S2S 底线保护：3s 短镜极速完成后 min_gap_wait=0，但提交到提交（S2S）仍须补齐至 210s（恢复期 240s）
            pol_s2s = TrafficPolicy(
                min_gap_sec=35.0,
                video_s2s_gap_sec=210.0,
                video_s2s_recovery_gap_sec=240.0,
                video_finish_floor_sec=75.0,
                video_finish_floor_recovery_sec=90.0,
            )
            ok_s2s, wait_s2s, _, rc_s2s = gov.check_pre_submit(10.0, 0.0, pol_s2s, current_ts=base_ts, action="i2v")
            self.assertTrue(ok_s2s)
            self.assertEqual(rc_s2s, EXIT_OK)
            self.assertAlmostEqual(wait_s2s, 170.0, places=1)
            # 超过 210s 后归零，且 upscale 不受视频 S2S/F2S 阻塞
            ok_s2s_ok, wait_s2s_ok, _, _ = gov.check_pre_submit(10.0, 0.0, pol_s2s, current_ts=base_ts + 175.0, action="i2v")
            self.assertTrue(ok_s2s_ok)
            self.assertEqual(wait_s2s_ok, 0.0)

            # 视频 F2S（完成到下一次起跑）底线保护：即使长渲染已耗尽 S2S（submit=base-260s, finish=base-30s），仍强守 F2S 75s（恢复期 90s）
            ledger_path.write_text(
                json.dumps(
                    {
                        "events": [
                            {
                                "ts": base_ts - 30.0,
                                "submit_start_ts": base_ts - 260.0,
                                "action": "i2v",
                                "credits": 18.0,
                                "outcome": "OK",
                                "exit_code": 0,
                                "recaptcha_tokens": 1,
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            ok_f2s, wait_f2s, _, rc_f2s = gov.check_pre_submit(18.0, 0.0, pol_s2s, current_ts=base_ts, action="i2v")
            self.assertTrue(ok_f2s)
            self.assertEqual(rc_f2s, EXIT_OK)
            self.assertAlmostEqual(wait_f2s, 45.0, places=1)
            # 恢复下 upscale 仍按 last_video_gen_ts 冷却逻辑校验，恢复原事件供下方 upscale 断言
            ledger_path.write_text(
                json.dumps(
                    {
                        "events": [
                            {
                                "ts": base_ts - 40.0,
                                "action": "i2v",
                                "credits": 10.0,
                                "outcome": "OK",
                                "exit_code": 0,
                                "recaptcha_tokens": 1,
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            ok_up_blk, rem_up, reason_up, rc_up_blk = gov.check_pre_submit(
                0.0, 0.0, pol, current_ts=base_ts, action="upscale"
            )
            self.assertFalse(ok_up_blk)
            self.assertEqual(rc_up_blk, EXIT_TRAFFIC_CAP)
            self.assertGreater(rem_up, 0.0)
            self.assertIn("900", reason_up)

            ok_up_ok, _, reason_up_ok, rc_up_ok = gov.check_pre_submit(
                0.0, 0.0, pol, current_ts=(base_ts - 40.0) + 901.0, action="upscale"
            )
            self.assertTrue(ok_up_ok, reason_up_ok)
            self.assertEqual(rc_up_ok, EXIT_OK)

    def test_real_gflow_video_and_character_entrypoints_reject_cold_before_work(self) -> None:
        import contextlib
        import io

        from flow_runner import main as video_main

        root = Path(self._lock_tmp.name)
        real_binary = root / "gflow.exe"
        real_binary.touch()
        flags = [
            "--project-root", str(root), "--episode", "第01集", "--gflow-bin", str(real_binary),
            "--ledger-path", str(root / "ledger.json"), "--session-mode", "cold",
        ]
        with patch("flow_runner.subprocess.Popen", side_effect=AssertionError("browser worker spawned")):
            for command in ("run", "upscale", "setup-characters"):
                with self.subTest(command=command), contextlib.redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(video_main([command, *flags]), 48)
                    self.assertIn("已禁用冷启模式", errors.getvalue())
        self.assertFalse((root / "ledger.json").exists())

    def test_character_warm_batch_creates_project_and_starts_once(self) -> None:
        import contextlib
        import io

        from flow_runner import main as video_main
        from flow_traffic_guard import TrafficGovernor, TrafficPolicy

        root = Path(self._lock_tmp.name)
        work = root / "中间文件" / "在制工作区" / "第01集"
        work.mkdir(parents=True)
        portrait = _touch_png(root / "portrait.png")
        manifest = work / "第三棒_视频推流投喂总表.json"
        manifest.write_text(json.dumps({"flow_character_cards": [
            {"role_id": "RoleAlpha", "portrait_png": str(portrait)},
            {"role_id": "RoleBeta", "portrait_png": str(portrait)},
        ]}), encoding="utf-8")
        governor = TrafficGovernor(root / "ledger.json")
        output = io.StringIO()
        with patch("flow_runner._run_gflow", side_effect=AssertionError("cold subprocess")), \
             contextlib.redirect_stdout(output):
            self.assertEqual(video_main([
                "setup-characters", "--project-root", str(root), "--episode", "第01集",
                "--ledger-path", str(governor.ledger_path), "--session-mode", "warm", "--worker-mock-ipc",
                "--daemon-state-file", str(root / "isolated_daemon.json"), "--min-gap-sec", "0",
                "--max-chrome-launches-15m", "1",
            ]), 0)
        self.assertEqual(json.loads(output.getvalue())["created"], 2)
        events = [e for e in governor.load()["events"] if e["action"] == "character"]
        self.assertEqual([e["session_mode"] for e in events], ["warm_init", "warm_reused"])
        self.assertEqual([e["chrome_launch"] for e in events], [True, False])
        traffic = governor.summarize(TrafficPolicy())
        self.assertEqual(traffic["chrome_launches_day"], 1)
        self.assertEqual(traffic["all_modal_day_count"], 0)

    def test_daemon_start_checks_silence_and_empty_launches_across_clis(self) -> None:
        import contextlib
        import io
        from unittest.mock import patch

        from flow_image_runner import main as image_main
        from flow_runner import main as video_main, stop_video_daemon
        from flow_traffic_guard import TrafficGovernor, TrafficPolicy

        root = Path(self._lock_tmp.name)
        state_file = root / "shared.json"
        gov = TrafficGovernor(root / "isolated.json")
        flags = ["--profile", "fixture-account", "--ledger-path", str(gov.ledger_path), "--daemon-state-file", str(state_file)]
        start = ["daemon", "start", *flags, "--worker-mock-ipc", "--max-chrome-launches-15m", "1"]
        gov.trip_breaker("mock WAF", requires_manual_reset=True, is_waf=True)
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with patch("flow_runner.subprocess.Popen", side_effect=AssertionError("started during silence")):
                    self.assertEqual(image_main(start), 43)
                gov.reset_breaker(force=True)
                self.assertEqual(image_main(start), 0)
                self.assertEqual(video_main(start), 0)
                self.assertEqual(image_main(["daemon", "status", *flags]), 0)
                self.assertEqual(video_main(["daemon", "stop", *flags]), 0)
                self.assertEqual(gov.summarize(TrafficPolicy())["chrome_launches_15m"], 1)
                self.assertEqual(gov.summarize(TrafficPolicy())["all_modal_day_count"], 0)
                with patch("flow_runner.subprocess.Popen", side_effect=AssertionError("restarted past cap")):
                    self.assertEqual(video_main(start), 42)
        finally:
            stop_video_daemon(state_file)

    def test_p0_is_chrome_launch_event_daemon_reused_without_explicit_flag(self) -> None:
        from flow_traffic_guard import _is_chrome_launch_event

        self.assertFalse(_is_chrome_launch_event({"action": "i2v", "session_mode": "daemon_reused", "recaptcha_tokens": 1}))
        self.assertFalse(_is_chrome_launch_event({"action": "upscale", "session_mode": "daemon_reused"}))
        self.assertTrue(_is_chrome_launch_event({"action": "i2v", "session_mode": "daemon_init", "recaptcha_tokens": 1}))

    def test_default_daemon_handshake_and_probe_reuse(self):
        import flow_runner as runner
        from flow_traffic_guard import TrafficGovernor
        pong = dict(ok=True, event="pong", requested_profile="", profile="resolved-account",
                    transport="ui_automation", visibility="headed", engine="playwright", chrome_channel="chrome",
                    gflow_version="0.114.0", idle_timeout_sec=1200, page_max_age_sec=3001, page_max_mints=8)
        options = dict(profile="", engine="auto", mock_ipc=False)
        with patch.object(runner, "_current_default_profile", return_value="resolved-account"):
            self.assertTrue(runner._daemon_capabilities_match(pong, **options))
            self.assertTrue(runner._daemon_capabilities_match({**pong, "engine": "playwright"}, **options))
            self.assertTrue(runner._daemon_capabilities_match({**pong, "requested_profile": "resolved-account"}, **options))
            self.assertFalse(runner._daemon_capabilities_match({**pong, "requested_profile": "other", "profile": "other"}, **options))
        with patch.object(runner, "_current_default_profile", return_value="switched-default"):
            self.assertFalse(runner._daemon_capabilities_match(pong, **options))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "custom-state.json"
            path.write_text(json.dumps(dict(port=1234, token="test", pid=os.getpid())))
            gov = TrafficGovernor(Path(directory) / "ledger.json")
            with patch.object(runner, "_current_default_profile", return_value="resolved-account"), \
                 patch.object(runner, "_daemon_rpc", return_value=pong), \
                 patch.object(runner, "start_video_daemon") as start:
                self.assertTrue(runner.probe_video_daemon(path, check_health=False, governor=gov, **options)["handshake_ok"])
                with patch.object(runner, "_daemon_rpc", side_effect=[pong, {"ok": True, "healthy": True}]):
                    client = runner.VideoDaemonSessionClient.connect_or_start(None, None, state_path=path, governor=gov)
                    self.assertTrue(client.already_running)
                    self.assertEqual(client.profile, "resolved-account")
                start.assert_not_called()

    def test_p0_profile_preserved_and_mock_ipc_rejects_mismatched_profile(self) -> None:
        from flow_runner import VideoWarmSessionClient, _gflow_args_to_video_worker_payload

        args = [
            "video", "i2v", "Calm street.",
            "-i", "/tmp/f1.png", "--aspect", "9:16", "--model", "veo-lite",
            "--out-file", "/tmp/out.mp4", "--project", "proj-p", "--profile", "acct_a",
        ]
        payload = _gflow_args_to_video_worker_payload("segment_01", args, "/tmp")
        self.assertEqual(payload.get("profile"), "acct_a")

        worker_script = SCRIPT_DIR / "flow_video_worker.py"
        with tempfile.TemporaryDirectory() as td:
            with VideoWarmSessionClient(
                sys.executable, worker_script, profile="acct_a", out_dir=td, mock_ipc=True
            ) as client:
                r_gen = client.generate_video({
                    "job_id": "s1", "mode": "t2v", "prompt": "hi", "profile": "acct_b",
                })
                self.assertFalse(r_gen["ok"])
                self.assertEqual(r_gen["exit_code"], 11)
                self.assertFalse(r_gen["request_sent"])
                self.assertIn("acct_a", r_gen["stderr"])
                self.assertIn("acct_b", r_gen["stderr"])

                r_up = client.upscale_video({
                    "job_id": "s2",
                    "media_id": "mid-2",
                    "project_id": "proj-2",
                    "output_file": str(Path(td) / "up.mp4"),
                    "profile": "acct_b",
                })
                self.assertFalse(r_up["ok"])
                self.assertEqual(r_up["exit_code"], 11)
                self.assertFalse(r_up["request_sent"])
                self.assertIn("acct_a", r_up["stderr"])
                self.assertIn("acct_b", r_up["stderr"])

    def test_p0_cmd_doctor_with_mocked_live_daemon_skips_auth_status_and_credits(self) -> None:
        import contextlib
        import io
        from argparse import Namespace
        from unittest.mock import patch
        from flow_runner import cmd_doctor

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            mcp_cfg = td_path / "mcp_config.json"
            mcp_cfg.write_text(json.dumps({"mcpServers": {"gflow": {"command": "gflow"}}}), encoding="utf-8")
            daemon_state = td_path / "daemon_state.json"
            ledger_path = td_path / "ledger.json"

            fake_daemon = {
                "alive": True,
                "healthy": True,
                "pid": 43210,
                "port": 51234,
                "profile": "acct_a",
                "browser_engine": "playwright",
                "jobs_run": 3,
                "state_file": str(daemon_state),
            }
            daemon_state.write_text(json.dumps(fake_daemon), encoding="utf-8")
            calls: list[list[str]] = []

            def _fake_gflow(_bin: str, argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                calls.append(list(argv))
                if argv == ["--version"]:
                    return subprocess.CompletedProcess(args=["gflow", *argv], returncode=0, stdout="gflow 0.110.0", stderr="")
                if argv == ["auth", "list", "--json"]:
                    return subprocess.CompletedProcess(args=["gflow", *argv], returncode=0, stdout='[{"name": "acct_a", "is_default": true}]', stderr="")
                raise AssertionError(f"Unexpected gflow invocation while daemon is live: {argv}")

            ns = Namespace(
                gflow_bin="gflow",
                profile="acct_a",
                daemon_state_file=str(daemon_state),
                ledger_path=str(ledger_path),
                min_gap_sec=35.0,
                max_per_hour=7,
                max_per_day=36,
                max_session_credits=120.0,
                max_daily_credits=600.0,
                min_remaining_credits=100.0,
                breaker_cooldown_sec=2700.0,
                block_peak=False,
                max_recaptcha_10m=8,
                char_cooldown_sec=900.0,
                browser_engine="auto",
            )
            out_buf = io.StringIO()
            with patch("flow_runner.MCP_CONFIG_PATH", mcp_cfg), \
                 patch("flow_runner.find_gflow_bin", return_value="gflow"), \
                 patch("flow_runner._is_pid_alive", return_value=True), \
                 patch("flow_runner._run_gflow", side_effect=_fake_gflow), \
                 contextlib.redirect_stdout(out_buf), \
                 contextlib.redirect_stderr(io.StringIO()):
                rc = cmd_doctor(ns)

            self.assertEqual(rc, 0)
            self.assertEqual(calls, [["--version"], ["auth", "list", "--json"]])
            report = json.loads(out_buf.getvalue())
            self.assertTrue(report["ok"])
            skipped = {"status": "skipped", "skip_reason": "active_daemon"}
            self.assertEqual(report["auth_status"], skipped)
            self.assertEqual(report["credits_probe"], skipped)
            self.assertEqual(report["daemon"]["alive"], True)
            self.assertEqual(report["daemon"]["pid"], 43210)
            self.assertEqual(report["daemon"]["state_file"], str(daemon_state))

    def test_p0_cmd_upscale_safety_and_warm_session_suite(self) -> None:
        import contextlib
        import io
        from unittest.mock import patch
        from flow_runner import VideoWarmSessionClient, main as runner_main
        from flow_traffic_guard import EXIT_HARD_BLOCK, EXIT_VALIDATION_ERROR, TrafficGovernor, TrafficPolicy

        def _setup_workspace(td: str, segments_spec: dict[str, dict]) -> tuple[Path, Path, Path, Path]:
            root = Path(td)
            wk = root / "中间文件" / "在制工作区" / "第01集"
            raw_dir = wk / "原始生成视频"
            raw_dir.mkdir(parents=True, exist_ok=True)
            seg_states: dict[str, dict] = {}
            for sid, spec in segments_spec.items():
                mp4 = raw_dir / f"{sid}.mp4"
                mp4.write_bytes(spec["orig_bytes"])
                seg_states[sid] = {
                    "status": "DONE",
                    "media_id": f"mid_{sid}",
                    "project_id": "proj-up-1",
                    "out_file": str(mp4),
                    "size_bytes": len(spec["orig_bytes"]),
                }
            (wk / "flow_run_state.json").write_text(
                json.dumps({"version": 1, "flow_project_id": "proj-up-1", "characters": {}, "segments": seg_states}, ensure_ascii=False),
                encoding="utf-8",
            )
            return root, wk, raw_dir, Path(td) / "ledger.json"

        # 1) Rejects --batch-size 6 (> 5)
        with tempfile.TemporaryDirectory() as td:
            root, _, _, ledger_path = _setup_workspace(td, {})
            with contextlib.redirect_stderr(io.StringIO()):
                rc_bs = runner_main([
                    "upscale", "--project-root", str(root), "--episode", "第01集",
                    "--batch-size", "6", "--session-mode", "warm", "--worker-mock-ipc",
                    "--daemon-state-file", str(Path(td) / "daemon_state.json"),
                    "--ledger-path", str(ledger_path), "--upscale-post-video-cooldown", "0",
                ])
            self.assertEqual(rc_bs, EXIT_VALIDATION_ERROR)

        # Invalid video scale and unavailable daemon dependencies must stop before submission.
        with tempfile.TemporaryDirectory() as td:
            root, _, raw, ledger_path = _setup_workspace(td, {"segment_01": {"orig_bytes": b"a" * 4096}})
            flags = [
                "upscale", "--project-root", str(root), "--episode", "第01集",
                "--segments", "segment_01", "--worker-mock-ipc",
                "--daemon-state-file", str(Path(td) / "daemon_state.json"), "--ledger-path", str(ledger_path),
            ]
            with patch("flow_runner._run_gflow") as cold, \
                 patch("flow_runner._worker_python", return_value=None), \
                 patch("flow_runner._probe_video_media", return_value={"valid": True, "duration_sec": 6.0}), \
                 patch("flow_runner.VideoWarmSessionClient") as warm, \
                 contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as invalid_scale:
                    runner_main([*flags, "--scale", "270p"])
                self.assertEqual(invalid_scale.exception.code, EXIT_VALIDATION_ERROR)
                self.assertEqual(runner_main([*flags, "--session-mode", "daemon"]), EXIT_HARD_BLOCK)
            cold.assert_not_called()
            warm.assert_not_called()
            self.assertEqual((raw / "segment_01.mp4").read_bytes(), b"a" * 4096)

        # 2) Rejects source video with duration_sec=16.5 (> 15.0) BEFORE calling worker
        with tempfile.TemporaryDirectory() as td:
            orig_bytes = b"ORIG_720P_LONG_" + (b"A" * 2048)
            root, wk, raw_dir, ledger_path = _setup_workspace(td, {"segment_01": {"orig_bytes": orig_bytes}})
            worker_calls = {"n": 0}

            def _should_not_run(self_c, payload, timeout=900.0):
                worker_calls["n"] += 1
                raise AssertionError("worker must not be called when source duration > 15s")

            probe_long = {
                "size_bytes": len(orig_bytes), "width": 720, "height": 1280,
                "duration_sec": 16.5, "has_video": True, "has_audio": True, "valid": True,
            }
            with patch("flow_runner._probe_video_media", return_value=probe_long), \
                 patch.object(VideoWarmSessionClient, "upscale_video", _should_not_run), \
                 contextlib.redirect_stdout(io.StringIO()), \
                 contextlib.redirect_stderr(io.StringIO()):
                rc_dur = runner_main([
                    "upscale", "--project-root", str(root), "--episode", "第01集",
                    "--segments", "segment_01", "--session-mode", "warm", "--worker-mock-ipc",
                    "--daemon-state-file", str(Path(td) / "daemon_state.json"),
                    "--ledger-path", str(ledger_path), "--upscale-post-video-cooldown", "0",
                ])
            self.assertEqual(rc_dur, EXIT_VALIDATION_ERROR)
            self.assertEqual(worker_calls["n"], 0)
            self.assertEqual((raw_dir / "segment_01.mp4").read_bytes(), orig_bytes)
            st_dur = json.loads((wk / "flow_run_state.json").read_text(encoding="utf-8"))
            self.assertEqual(st_dur["segments"]["segment_01"]["status"], "UPSCALE_REJECTED_DURATION")

        # 2b) Accepts 15.000s video whose AAC container format.duration is 15.040s, but still rejects video_duration_sec=15.2
        with tempfile.TemporaryDirectory() as td:
            orig_bytes = b"ORIG_720P_15S_" + (b"C" * 2048)
            root, wk, raw_dir, ledger_path = _setup_workspace(td, {"segment_01": {"orig_bytes": orig_bytes}})
            probe_15s_orig = {
                "size_bytes": len(orig_bytes), "width": 720, "height": 1280,
                "duration_sec": 15.04, "video_duration_sec": 15.0,
                "has_video": True, "has_audio": True, "valid": True,
            }
            probe_15s_up = {
                "size_bytes": 4096, "width": 1080, "height": 1920,
                "duration_sec": 15.019, "video_duration_sec": 15.0,
                "has_video": True, "has_audio": True, "valid": True,
            }

            def _fake_probe_15s(path: Path):
                if Path(path).resolve() == (raw_dir / "segment_01.mp4").resolve():
                    return dict(probe_15s_orig)
                return dict(probe_15s_up)

            with patch("flow_runner._probe_video_media", side_effect=_fake_probe_15s), \
                 patch("flow_runner.time.sleep", return_value=None), \
                 contextlib.redirect_stdout(io.StringIO()), \
                 contextlib.redirect_stderr(io.StringIO()):
                rc_15s = runner_main([
                    "upscale", "--project-root", str(root), "--episode", "第01集",
                    "--segments", "segment_01", "--session-mode", "warm", "--worker-mock-ipc",
                    "--daemon-state-file", str(Path(td) / "daemon_state.json"),
                    "--ledger-path", str(ledger_path), "--upscale-post-video-cooldown", "0",
                    "--min-gap-sec", "0", "--cooldown-min", "0", "--cooldown-max", "0",
                    "--char-cooldown-sec", "0",
                ])
            self.assertEqual(rc_15s, 0)
            self.assertNotEqual((raw_dir / "segment_01.mp4").read_bytes(), orig_bytes)
            st_15s = json.loads((wk / "flow_run_state.json").read_text(encoding="utf-8"))
            self.assertEqual(st_15s["segments"]["segment_01"]["status"], "UPSCALED")

        with tempfile.TemporaryDirectory() as td:
            orig_bytes = b"ORIG_720P_152S_" + (b"E" * 2048)
            root, wk, raw_dir, ledger_path = _setup_workspace(td, {"segment_01": {"orig_bytes": orig_bytes}})
            probe_152 = {
                "size_bytes": len(orig_bytes), "width": 720, "height": 1280,
                "duration_sec": 15.24, "video_duration_sec": 15.2,
                "has_video": True, "has_audio": True, "valid": True,
            }
            with patch("flow_runner._probe_video_media", return_value=probe_152), \
                 patch.object(VideoWarmSessionClient, "upscale_video", side_effect=AssertionError("must not call")), \
                 contextlib.redirect_stdout(io.StringIO()), \
                 contextlib.redirect_stderr(io.StringIO()):
                rc_152 = runner_main([
                    "upscale", "--project-root", str(root), "--episode", "第01集",
                    "--segments", "segment_01", "--session-mode", "warm", "--worker-mock-ipc",
                    "--daemon-state-file", str(Path(td) / "daemon_state.json"),
                    "--ledger-path", str(ledger_path), "--upscale-post-video-cooldown", "0",
                ])
            self.assertEqual(rc_152, EXIT_VALIDATION_ERROR)
            st_152 = json.loads((wk / "flow_run_state.json").read_text(encoding="utf-8"))
            self.assertEqual(st_152["segments"]["segment_01"]["status"], "UPSCALE_REJECTED_DURATION")

        # 3) Rejects non-1080p (720x1280), audio-stripped (has_audio False), and corrupt 50-byte output
        orig_720_bytes = b"ORIG_720P_KEEP_" + (b"B" * 2048)
        orig_probe_ok = {
            "size_bytes": len(orig_720_bytes), "width": 720, "height": 1280,
            "duration_sec": 6.0, "has_video": True, "has_audio": True, "valid": True,
        }
        bad_720_probe = {
            "size_bytes": 4096, "width": 720, "height": 1280,
            "duration_sec": 6.0, "has_video": True, "has_audio": True, "valid": True,
        }
        bad_no_audio_probe = {
            "size_bytes": 4096, "width": 1080, "height": 1920,
            "duration_sec": 6.0, "has_video": True, "has_audio": False, "valid": True,
        }
        for case_name, up_probe, corrupt_50 in (
            ("non_1080p", bad_720_probe, False),
            ("audio_stripped", bad_no_audio_probe, False),
            ("duration_mismatch", {**bad_no_audio_probe, "has_audio": True, "duration_sec": 8.0}, False),
            ("corrupt_50b", orig_probe_ok, True),
        ):
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as td:
                root, wk, raw_dir, ledger_path = _setup_workspace(td, {"segment_01": {"orig_bytes": orig_720_bytes}})
                orig_up = VideoWarmSessionClient.upscale_video

                def _probe_side_effect(path: Path, _orig=orig_probe_ok, _up=up_probe):
                    if Path(path).resolve() == (raw_dir / "segment_01.mp4").resolve():
                        return dict(_orig)
                    return dict(_up)

                def _maybe_corrupt_up(self_c, payload, timeout=900.0, _corrupt=corrupt_50):
                    res = orig_up(self_c, payload, timeout=timeout)
                    if _corrupt and res.get("ok"):
                        Path(res["output_file"]).write_bytes(b"X" * 50)
                        res["size"] = 50
                    return res

                with patch("flow_runner._probe_video_media", side_effect=_probe_side_effect), \
                     patch("flow_runner.time.sleep", return_value=None), \
                     patch.object(VideoWarmSessionClient, "upscale_video", _maybe_corrupt_up), \
                     contextlib.redirect_stdout(io.StringIO()), \
                     contextlib.redirect_stderr(io.StringIO()):
                    rc_bad = runner_main([
                        "upscale", "--project-root", str(root), "--episode", "第01集",
                        "--segments", "segment_01", "--session-mode", "warm", "--worker-mock-ipc",
                        "--daemon-state-file", str(Path(td) / "daemon_state.json"),
                        "--ledger-path", str(ledger_path), "--upscale-post-video-cooldown", "0",
                        "--min-gap-sec", "0", "--cooldown-min", "0", "--cooldown-max", "0",
                        "--char-cooldown-sec", "0",
                    ])
                self.assertNotEqual(rc_bad, 0)
                self.assertEqual((raw_dir / "segment_01.mp4").read_bytes(), orig_720_bytes)
                st_bad = json.loads((wk / "flow_run_state.json").read_text(encoding="utf-8"))
                self.assertEqual(st_bad["segments"]["segment_01"]["status"], "DONE")

        # 4) Succeeds on 2-clip warm batch when valid 1080x1920 + has_audio=True
        with tempfile.TemporaryDirectory() as td:
            b1 = b"ORIG_CLIP_1_" + (b"1" * 2048)
            b2 = b"ORIG_CLIP_2_" + (b"2" * 2048)
            root, wk, raw_dir, ledger_path = _setup_workspace(
                td, {"segment_01": {"orig_bytes": b1}, "segment_02": {"orig_bytes": b2}}
            )

            def _probe_valid(path: Path) -> dict:
                p = Path(path).resolve()
                if p.parent == raw_dir.resolve():
                    return {
                        "size_bytes": p.stat().st_size, "width": 720, "height": 1280,
                        "duration_sec": 6.0, "has_video": True, "has_audio": True, "valid": True,
                    }
                return {
                    "size_bytes": p.stat().st_size, "width": 1080, "height": 1920,
                    "duration_sec": 6.0, "has_video": True, "has_audio": True, "valid": True,
                }

            out_buf = io.StringIO()
            with patch("flow_runner._probe_video_media", side_effect=_probe_valid), \
                 patch("flow_runner.time.sleep", return_value=None), \
                 contextlib.redirect_stdout(out_buf), \
                 contextlib.redirect_stderr(io.StringIO()):
                rc_ok = runner_main([
                    "upscale", "--project-root", str(root), "--episode", "第01集",
                    "--segments", "segment_01,segment_02", "--batch-size", "2",
                    "--session-mode", "warm", "--worker-mock-ipc",
                    "--daemon-state-file", str(Path(td) / "daemon_state.json"),
                    "--ledger-path", str(ledger_path), "--upscale-post-video-cooldown", "0",
                    "--min-gap-sec", "0", "--cooldown-min", "0", "--cooldown-max", "0",
                    "--char-cooldown-sec", "0",
                ])
            self.assertEqual(rc_ok, 0)
            res_ok = json.loads(out_buf.getvalue())
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["upscaled"], ["segment_01", "segment_02"])
            self.assertEqual(res_ok["session_mode"], "warm")

            bak_dir = wk / "原始生成视频_720p备份"
            self.assertEqual((bak_dir / "segment_01.mp4").read_bytes(), b1)
            self.assertEqual((bak_dir / "segment_02.mp4").read_bytes(), b2)
            self.assertNotEqual((raw_dir / "segment_01.mp4").read_bytes(), b1)
            self.assertNotEqual((raw_dir / "segment_02.mp4").read_bytes(), b2)

            st_ok = json.loads((wk / "flow_run_state.json").read_text(encoding="utf-8"))
            for sid in ("segment_01", "segment_02"):
                self.assertEqual(st_ok["segments"][sid]["status"], "UPSCALED")
                self.assertEqual(st_ok["segments"][sid]["upscaled_width"], 1080)
                self.assertEqual(st_ok["segments"][sid]["upscaled_height"], 1920)
                self.assertTrue(st_ok["segments"][sid]["upscaled_has_audio"])

            events = json.loads(ledger_path.read_text(encoding="utf-8"))["events"]
            self.assertEqual([ev["session_mode"] for ev in events], ["warm_init", "warm_init", "warm_reused"])
            self.assertEqual([ev["chrome_launch"] for ev in events], [True, True, False])
            summary = TrafficGovernor(ledger_path).summarize(TrafficPolicy())
            self.assertEqual(summary["chrome_launches_day"], 1)

    def test_p2_render_progress_markdown_waf_slowdown_display(self) -> None:
        from flow_plan_builder import render_progress_markdown

        md = render_progress_markdown(
            {"episode": "第01集", "project_root": "/tmp/proj", "jobs": []},
            {},
            {
                "hour_count": 1,
                "max_per_hour": 7,
                "waf_window_tokens": 2,
                "effective_max_recaptcha_per_window": 6,
                "max_recaptcha_per_window": 8,
            },
            "flow_runner.py",
        )
        self.assertIn("2/6(降速生效)", md)

    def test_v2_video_worker_hot_tab_rotation_and_403_disposal(self) -> None:
        import asyncio
        import flow_video_worker as video_worker
        from flow_runner import VideoWarmSessionClient

        # 1) _WarmPageLifecycle 常规/恢复期/超时上限
        lc = video_worker._WarmPageLifecycle(max_mints=10, max_age_sec=3600.0, recovery_max_mints=6, recovery_max_age_sec=2700.0)
        eff_m, eff_a = lc.effective_limits(recent_waf_recovery=False)
        self.assertGreaterEqual(eff_m, 8)
        self.assertLessEqual(eff_m, 10)
        self.assertGreaterEqual(eff_a, 3600.0 * 0.83)
        self.assertLessEqual(eff_a, 3600.0)

        rec_m, rec_a = lc.effective_limits(recent_waf_recovery=True)
        self.assertLessEqual(rec_m, 6)
        self.assertLessEqual(rec_a, 2700.0)

        lc_age = video_worker._WarmPageLifecycle(max_mints=10, max_age_sec=1.0)
        lc_age.page_created_ts -= 2.0
        self.assertIn("max_age_reached", lc_age.rotation_reason() or "")

        # 2) async _rotate_warm_page 绑定新页签并关闭旧页签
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
                return FakePage(f"v_new_{self.counter}")

        class FakeTransport:
            def __init__(self, p: FakePage) -> None:
                self._page = p
                self._deferred_park_pending = True

        async def _check_async_rotate() -> None:
            q: asyncio.Queue[FakePage] = asyncio.Queue()
            old_p = FakePage("v_old")
            q.put_nowait(old_p)
            client = type("FakeClient", (), {})()
            client._context = FakeContext()
            client._pages = [old_p]
            client._page = old_p
            client._page_queue = q
            client.transport = FakeTransport(old_p)
            res = await video_worker._rotate_warm_page(client, "video_rotate")
            self.assertTrue(res["rotated"])
            self.assertTrue(old_p.closed)
            self.assertEqual(client._page.name, "v_new_1")
            self.assertEqual(client.transport._page.name, "v_new_1")
            self.assertFalse(client.transport._deferred_park_pending)

        asyncio.run(_check_async_rotate())

        # 3) --mock-ipc 验证 rotate_page IPC、page_max_mints=2 自动换新与 403 立即销毁旧页签
        worker_script = SCRIPT_DIR / "flow_video_worker.py"
        with tempfile.TemporaryDirectory() as td:
            with VideoWarmSessionClient(
                sys.executable,
                worker_script,
                out_dir=Path(td) / "vid_out",
                mock_ipc=True,
                page_max_mints=2,
                page_max_age_sec=3600.0,
            ) as client:
                r_rot = client._send_op("rotate_page", {"reason": "manual_video_rotate"})
                self.assertTrue(r_rot["ok"])
                self.assertEqual(r_rot["event"], "page_rotated")
                self.assertTrue(r_rot["rotated"])
                self.assertEqual(r_rot["page_mints"], 0)
                self.assertEqual(r_rot["page_rotations"], 1)

                r1 = client.generate_video({"job_id": "s1", "prompt": "a boy walking", "mode": "t2v", "model": "veo-3.1-lite"})
                self.assertTrue(r1["ok"])
                r2 = client.generate_video({"job_id": "s2", "prompt": "a girl running", "mode": "t2v", "model": "veo-3.1-lite"})
                self.assertTrue(r2["ok"])
                r3 = client.generate_video({"job_id": "s3", "prompt": "wind over trees", "mode": "t2v", "model": "veo-3.1-lite"})
                self.assertTrue(r3["ok"])
                self.assertGreaterEqual(r3["page_rotations"], 2)

                r_pre = client._send_op("rotate_page", {"reason": "reset_before_waf"})
                self.assertTrue(r_pre["ok"])
                prev_rot = r_pre["page_rotations"]

                r_waf = client.generate_video({
                    "job_id": "s_waf",
                    "prompt": "city skyline",
                    "mode": "t2v",
                    "model": "veo-3.1-lite",
                    "mock_behavior": "waf",
                })
                self.assertFalse(r_waf["ok"])
                self.assertTrue(r_waf["page_disposed_on_403"])
                self.assertEqual(r_waf["page_mints"], 0)
                self.assertEqual(r_waf["page_rotations"], prev_rot)
                self.assertTrue(r_waf["session_dead"])
                self.assertEqual(client.proc.wait(timeout=10), 0)

    def test_v2_run_rejects_360p_unless_allow_360p(self) -> None:
        import contextlib
        import io
        from flow_runner import main as runner_main
        from flow_traffic_guard import EXIT_OK, EXIT_VALIDATION_ERROR

        for flag_style in (["--resolution", "360p"], ["--resolution=360p"]):
            with self.subTest(flag_style=flag_style), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                wk = root / "中间文件" / "在制工作区" / "第01集"
                raw_dir = wk / "原始生成视频"
                raw_dir.mkdir(parents=True, exist_ok=True)
                out_mp4 = raw_dir / "segment_01.mp4"
                plan = {
                    "ok": True,
                    "episode": "第01集",
                    "project_root": str(root),
                    "batch_size": 4,
                    "jobs": [
                        {
                            "segment_id": "segment_01",
                            "wave_id": 1,
                            "actionable": True,
                            "subcmd": "t2v",
                            "mode": "t2v",
                            "model_alias": "veo-3.1-lite",
                            "duration_sec": 4.0,
                            "est_credits": 10.0,
                            "out_file": str(out_mp4),
                            "gflow_args": [
                                "video", "t2v", "A calm river at dawn",
                                "--model", "veo-3.1-lite",
                                *flag_style,
                                "--out-file", str(out_mp4),
                            ],
                        }
                    ],
                }
                (wk / "flow_run_plan.json").write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
                ledger_path = root / "ledger.json"
                daemon_state = root / "daemon_state.json"

                err_buf = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_buf):
                    rc_block = runner_main([
                        "run", "--project-root", str(root), "--episode", "第01集",
                        "--session-mode", "warm", "--worker-mock-ipc",
                        "--daemon-state-file", str(daemon_state),
                        "--ledger-path", str(ledger_path),
                        "--skip-credit-probe",
                        "--min-gap-sec", "0", "--cooldown-min", "0", "--cooldown-max", "0",
                        "--char-cooldown-sec", "0",
                    ])
                self.assertEqual(rc_block, EXIT_VALIDATION_ERROR)
                self.assertIn("360p", err_buf.getvalue())
                self.assertFalse(out_mp4.exists())
                self.assertFalse(ledger_path.exists())

                out_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(io.StringIO()):
                    rc_allow = runner_main([
                        "run", "--project-root", str(root), "--episode", "第01集",
                        "--allow-360p",
                        "--session-mode", "warm", "--worker-mock-ipc",
                        "--daemon-state-file", str(daemon_state),
                        "--ledger-path", str(ledger_path),
                        "--skip-credit-probe",
                        "--min-gap-sec", "0", "--cooldown-min", "0", "--cooldown-max", "0",
                        "--char-cooldown-sec", "0",
                    ])
                self.assertEqual(rc_allow, EXIT_OK)
                res_allow = json.loads(out_buf.getvalue())
                self.assertTrue(res_allow["ok"])
                self.assertEqual(res_allow["completed_in_this_run"], ["segment_01"])
                self.assertTrue(out_mp4.is_file())

    def test_windows_daemon_breakaway_and_winerror5_fallback(self) -> None:
        import flow_runner as runner

        with tempfile.TemporaryDirectory() as td:
            log_file = Path(td) / "daemon.log"
            calls: list[int] = []
            fake_proc = object()
            breakaway_flag = int(getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000))
            base_flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)) | int(
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            )
            detached_flag = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))

            def _fake_popen_fallback(cmd, **kwargs):
                flags = int(kwargs.get("creationflags", 0))
                calls.append(flags)
                self.assertEqual(flags & detached_flag, 0)
                if flags & breakaway_flag:
                    err = PermissionError(13, "Access is denied")
                    err.winerror = 5
                    raise err
                return fake_proc

            with patch.object(runner.os, "name", "nt"), \
                 patch.object(runner.subprocess, "CREATE_NO_WINDOW", int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)), create=True), \
                 patch.object(runner.subprocess, "CREATE_NEW_PROCESS_GROUP", int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)), create=True), \
                 patch.object(runner.subprocess, "Popen", side_effect=_fake_popen_fallback):
                proc, broke = runner._spawn_video_daemon_process(["py", "worker.py"], {}, log_file, allow_breakaway=True)
            self.assertIs(proc, fake_proc)
            self.assertFalse(broke)
            self.assertEqual(calls, [base_flags | breakaway_flag, base_flags])

            calls.clear()
            with patch.object(runner.os, "name", "nt"), \
                 patch.object(runner.subprocess, "CREATE_NO_WINDOW", int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)), create=True), \
                 patch.object(runner.subprocess, "CREATE_NEW_PROCESS_GROUP", int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)), create=True), \
                 patch.object(runner.subprocess, "Popen", return_value=fake_proc) as mock_popen:
                proc2, broke2 = runner._spawn_video_daemon_process(["py", "worker.py"], {}, log_file, allow_breakaway=True)
            self.assertIs(proc2, fake_proc)
            self.assertTrue(broke2)
            self.assertEqual(int(mock_popen.call_args.kwargs["creationflags"]), base_flags | breakaway_flag)

    def test_daemon_serve_foreground_releases_lock_and_respects_silence(self) -> None:
        import contextlib
        import io
        import threading
        import time
        from flow_image_runner import main as image_main
        from flow_runner import main as video_main, probe_video_daemon, stop_video_daemon
        from flow_traffic_guard import SingleFlightLock, TrafficGovernor

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ledger_path = root / "ledger.json"
            state_file = root / "daemon_serve_state.json"
            lock_path = root / "test_serve.lock"
            gov = TrafficGovernor(ledger_path)
            gov.trip_breaker("mock WAF 403", requires_manual_reset=True, is_waf=True)

            serve_args = [
                "daemon", "serve",
                "--ledger-path", str(ledger_path),
                "--lock-path", str(lock_path),
                "--daemon-state-file", str(state_file),
                "--profile", "serve_mock",
                "--engine", "playwright",
                "--out-dir", str(root),
                "--worker-mock-ipc",
            ]
            try:
                # 1) 静默熔断期内严禁启动，返回 exit 43 且不拉起任何子进程
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                     patch("flow_runner.subprocess.Popen", side_effect=AssertionError("started during silence")):
                    self.assertEqual(image_main(serve_args), 43)

                gov.reset_breaker(force=True)
                serve_rc: list[int] = []
                serve_out = io.StringIO()

                def _run_serve() -> None:
                    with contextlib.redirect_stdout(serve_out), contextlib.redirect_stderr(io.StringIO()):
                        serve_rc.append(image_main(serve_args))

                t = threading.Thread(target=_run_serve, daemon=True)
                t.start()

                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline:
                    if not t.is_alive() or serve_out.getvalue().strip():
                        break
                    time.sleep(0.05)

                self.assertTrue(t.is_alive(), msg=f"daemon serve exited early: rc={serve_rc}, out={serve_out.getvalue()}")
                self.assertTrue(bool(serve_out.getvalue().strip()), msg="daemon serve did not emit ready JSON before timeout")
                healthy_info = probe_video_daemon(
                    state_file, profile="serve_mock", engine="playwright", mock_ipc=True, governor=gov,
                )
                self.assertIsNotNone(healthy_info)
                self.assertTrue(healthy_info["healthy"])

                # 2) 前台常驻就绪并输出 ready JSON 时，全局单飞锁必已释放，允许 run / upscale 获取锁复用该 daemon
                with SingleFlightLock(lock_path):
                    pass

                # 3) 通过 daemon stop 优雅关停后，daemon serve 前台进程干净退出 0 并清理状态文件
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_stop = video_main([
                        "daemon", "stop",
                        "--ledger-path", str(ledger_path),
                        "--daemon-state-file", str(state_file),
                        "--profile", "serve_mock",
                    ])
                self.assertEqual(rc_stop, 0)
                t.join(timeout=15.0)
                self.assertFalse(t.is_alive())
                self.assertEqual(serve_rc, [0])
                self.assertFalse(state_file.exists())
                out_json = json.loads(serve_out.getvalue().strip().splitlines()[0])
                self.assertTrue(out_json["ok"])
                self.assertTrue(out_json["foreground"])
            finally:
                stop_video_daemon(state_file)

    def test_cmd_daemon_start_refuses_before_chrome_when_windows_job_blocks_detached(self) -> None:
        """宿主 Windows Job Object 禁止脱离且退出即杀子进程时，daemon start 必须在启动 Chrome 前直接拒启（零冷启消耗）。"""
        import contextlib
        import io
        import flow_runner as runner

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ledger_path = root / "ledger.json"
            state_file = root / "daemon_state.json"
            lock_path = root / "test_job_guard.lock"
            base_args = [
                "daemon", "start",
                "--ledger-path", str(ledger_path),
                "--lock-path", str(lock_path),
                "--daemon-state-file", str(state_file),
                "--profile", "job_guard_prof",
                "--engine", "playwright",
                "--out-dir", str(root),
            ]

            # 1) 无健康 daemon 且宿主 Job Object 阻断脱离：必须返回 EXIT_HARD_BLOCK 且严禁调用 start_video_daemon
            err_buf = io.StringIO()
            with patch.object(runner, "probe_video_daemon", return_value=None), \
                 patch.object(
                     runner,
                     "_windows_job_blocks_background_daemon",
                     return_value={"in_job": True, "kill_on_close": True, "breakaway_ok": False, "blocks_detached": True},
                 ), \
                 patch.object(runner, "start_video_daemon", side_effect=AssertionError("must not launch Chrome when job blocks breakaway")), \
                 contextlib.redirect_stdout(io.StringIO()), \
                 contextlib.redirect_stderr(err_buf):
                rc = runner.main(base_args)
            self.assertEqual(rc, runner.EXIT_HARD_BLOCK)
            self.assertIn("daemon serve", err_buf.getvalue())
            self.assertIn("KILL_ON_JOB_CLOSE", err_buf.getvalue())

            # 2) 已有外部 daemon serve 健康在跑时：直接返回 already_running=True，零新启 Chrome
            out_buf = io.StringIO()
            with patch.object(
                     runner,
                     "probe_video_daemon",
                     return_value={"healthy": True, "pid": 99999, "port": 18503, "profile": "job_guard_prof"},
                 ), \
                 patch.object(
                     runner,
                     "_windows_job_blocks_background_daemon",
                     return_value={"in_job": True, "kill_on_close": True, "breakaway_ok": False, "blocks_detached": True},
                 ), \
                 patch.object(runner, "start_video_daemon", side_effect=AssertionError("already running should not relaunch")), \
                 contextlib.redirect_stdout(out_buf), \
                 contextlib.redirect_stderr(io.StringIO()):
                rc_existing = runner.main(base_args)
            self.assertEqual(rc_existing, 0)
            self.assertTrue(json.loads(out_buf.getvalue())["already_running"])

            # 3) 显式 --allow-non-breakaway 可按需放行
            out_override = io.StringIO()
            with patch.object(runner, "probe_video_daemon", return_value=None), \
                 patch.object(runner, "find_gflow_bin", return_value="gflow"), \
                 patch.object(runner, "_worker_python", return_value=sys.executable), \
                 patch.object(
                     runner,
                     "_windows_job_blocks_background_daemon",
                     return_value={"in_job": True, "kill_on_close": True, "breakaway_ok": False, "blocks_detached": True},
                 ), \
                 patch.object(runner, "start_video_daemon", return_value={"ok": True, "pid": 12345, "already_running": False}) as mock_start, \
                 contextlib.redirect_stdout(out_override), \
                 contextlib.redirect_stderr(io.StringIO()):
                rc_allow = runner.main([*base_args, "--allow-non-breakaway"])
            self.assertEqual(rc_allow, 0)
            mock_start.assert_called_once()

    def test_video_local_upload_extra_gap_buffer_and_uuid_zero_overhead(self) -> None:
        """视频真本地上传按文件数自动叠加温和缓冲（封顶 45s），站内 0 上传 UUID 复用零额外等待。"""
        from flow_traffic_guard import EXIT_OK, TrafficGovernor, TrafficPolicy

        base_ts = 1_760_000_000.0
        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "ledger.json"
            ledger.write_text(
                json.dumps(
                    {
                        "events": [
                            {
                                "ts": base_ts - 40.0,
                                "action": "i2v",
                                "credits": 18.0,
                                "outcome": "OK",
                                "exit_code": 0,
                                "recaptcha_tokens": 1,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            gov = TrafficGovernor(ledger)
            pol = TrafficPolicy(min_gap_sec=35.0, video_s2s_gap_sec=0.0, video_finish_floor_sec=0.0, r2v_extra_gap_sec=20.0)

            # 0 上传（站内 UUID 复用）：已过 40s >= 35s -> 0s 等待
            ok0, wait0, _, rc0 = gov.check_pre_submit(
                18.0, 0.0, pol, current_ts=base_ts, action="i2v", est_uploads=0
            )
            self.assertTrue(ok0)
            self.assertEqual(rc0, EXIT_OK)
            self.assertEqual(wait0, 0.0)

            # 1 张本地上传 i2v：35 + 15 = 50s -> 需再等 10.0s
            ok1, wait1, _, rc1 = gov.check_pre_submit(
                18.0, 0.0, pol, current_ts=base_ts, action="i2v", has_uploads=True, est_uploads=1
            )
            self.assertTrue(ok1)
            self.assertEqual(rc1, EXIT_OK)
            self.assertAlmostEqual(wait1, 10.0, places=1)

            # 4 张本地上传 r2v：max(20, 15 + 3*8=39) = 39s -> 35 + 39 = 74s -> 需再等 34.0s
            ok4, wait4, _, rc4 = gov.check_pre_submit(
                30.0, 0.0, pol, current_ts=base_ts, action="r2v", has_uploads=True, est_uploads=4
            )
            self.assertTrue(ok4)
            self.assertEqual(rc4, EXIT_OK)
            self.assertAlmostEqual(wait4, 34.0, places=1)

            # 8 张本地上传封顶 45s：35 + 45 = 80s -> 需再等 40.0s
            ok8, wait8, _, rc8 = gov.check_pre_submit(
                30.0, 0.0, pol, current_ts=base_ts, action="r2v", has_uploads=True, est_uploads=8
            )
            self.assertTrue(ok8)
            self.assertEqual(rc8, EXIT_OK)
            self.assertAlmostEqual(wait8, 40.0, places=1)

    def test_veo_lite_resolution_720p_auto_omitted_in_worker_payload(self) -> None:
        """veo-lite 携带 --resolution 720p 时自动剥离防 exit=11；omni 保留 720p；非 720p 显式冲突保留。"""
        import contextlib
        import io
        import flow_runner as runner

        with tempfile.TemporaryDirectory() as td:
            f1 = Path(td) / "f1.png"
            f1.write_bytes(b"\x89PNG\r\n\x1a\n")
            out_dir = Path(td) / "out"

            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                p_veo = runner._gflow_args_to_video_worker_payload(
                    "segment_04",
                    ["video", "i2v", "prompt", "-i", str(f1), "--aspect", "9:16", "--model", "veo-lite", "--resolution", "720p"],
                    out_dir,
                    timeout_s=600.0,
                )
            self.assertNotIn("resolution", p_veo)
            self.assertIn("自动省略 --resolution 720p", err_buf.getvalue())

            p_omni = runner._gflow_args_to_video_worker_payload(
                "segment_05",
                ["video", "i2v", "prompt", "-i", str(f1), "--aspect", "9:16", "--model", "omni-1.2-flash", "--resolution", "720p"],
                out_dir,
                timeout_s=600.0,
            )
            self.assertEqual(p_omni.get("resolution"), "720p")

            p_veo_1080 = runner._gflow_args_to_video_worker_payload(
                "segment_04",
                ["video", "i2v", "prompt", "-i", str(f1), "--aspect", "9:16", "--model", "veo-lite", "--resolution", "1080p"],
                out_dir,
                timeout_s=600.0,
            )
            self.assertEqual(p_veo_1080.get("resolution"), "1080p")

    def test_lint_flow_prompt_hygiene_catches_text_bleed_and_backward_refs(self) -> None:
        """色温数值/色号与向后引用词触发 warning；4K/2K 分辨率词与自包含客观状态零误报。"""
        import flow_plan_builder as builder

        dirty = (
            "[1. Subject] The same man from seg 1, still wet as before, standing by the doorway. "
            "[5. Lighting] Warm 3200K tungsten key with #1A2B3C shadow fill."
        )
        warns = builder.lint_flow_prompt_hygiene(dirty)
        joined = "\n".join(warns)
        self.assertIn("PROMPT_TEXT_BLEED(3200K)", joined)
        self.assertIn("PROMPT_TEXT_BLEED(#1A2B3C)", joined)
        self.assertIn("PROMPT_BACKWARD_REF(from seg 1)", joined)
        self.assertIn("PROMPT_BACKWARD_REF(The same man)", joined)
        self.assertIn("PROMPT_BACKWARD_REF(as before)", joined)
        self.assertIn("PROMPT_BACKWARD_REF(still wet)", joined)

        clean = (
            "[1. Subject] Young soldier in a rain-soaked dark wool coat gripping a steel helmet. "
            "[5. Lighting] Warm amber tungsten key light from left, deep slate shadows, crisp 4K cinema film grain."
        )
        self.assertEqual(builder.lint_flow_prompt_hygiene(clean), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
