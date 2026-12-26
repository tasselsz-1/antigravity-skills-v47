#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""针对本次 V4.7 修复项（W1/W3/W4/W5/W6/W7/W8/W9 及全链相对链接）的专项自动化验证脚本。"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import struct
import sys
import tempfile
import zlib
from pathlib import Path
from urllib.parse import unquote

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import batch_ops
import cloud_pipeline
import flow_plan_builder as fpb
import v41_batch_guards as guards
import v42_fcpxml_and_master_qc as v42_qc

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    tag = "PASS" if ok else "FAIL"
    print(f"[{tag}] {name} | {detail}", flush=True)


def test_w5_retirement_and_aliases() -> None:
    # 1. omni-flash / Omni Flash / Omni Flash 1.1 on 2026-12-05 & 2026-12-06 -> MUST hard block
    for raw in ("omni-flash", "Omni Flash", "Omni Flash 1.1", "omni-1.1-flash", "Omni_1_1"):
        errs, warns = guards.validate_flow_segment_rule(
            "segment_01", raw, "Frames", 6.0, as_of_date="2026-12-05"
        )
        check(
            f"W5-retire-block:{raw}",
            any("FLOW_MODEL_RETIRED_2026_12_05" in e for e in errs),
            f"errs={errs}",
        )

    # 2. omni-flash non-discrete duration 5s / 9s on 2026-11-27 -> invalid duration + sunset warn
    errs9, warns9 = guards.validate_flow_segment_rule(
        "segment_02", "omni-flash", "Frames", 9.0, as_of_date="2026-11-27"
    )
    check(
        "W5-omni-flash-9s-and-warn",
        any("FLOW_INVALID_DURATION_OMNI_1_1" in e for e in errs9)
        and any("SUNSET_WARN_2026_12_05" in w for w in warns9),
        f"errs={errs9}, warns={warns9}",
    )

    # 3. Omni Flash 1.2 + extra_hdr with segment_11 & 11.0s on 2026-12-06 -> MUST PASS (no false positive!)
    errs12, warns12 = guards.validate_flow_segment_rule(
        "segment_11",
        "Omni Flash 1.2 | Ingredients | 11s",
        "Ingredients",
        11.0,
        extra_hdr="### segment_11 (00:45-00:56, 11.0s) | Omni Flash 1.2",
        as_of_date="2026-12-06",
    )
    check(
        "W5-no-seg11-false-positive",
        len(errs12) == 0 and len(warns12) == 0,
        f"errs={errs12}, warns={warns12}",
    )

    # 4. Omni Flash 1.1 + extra_hdr with segment_12 on 2026-12-06 -> MUST REJECT (no seg12 bypass!)
    errs11_s12, _ = guards.validate_flow_segment_rule(
        "segment_12",
        "Omni Flash 1.1 | Frames | 6s",
        "Frames",
        6.0,
        extra_hdr="### segment_12 (01:00-01:06, 6.0s)",
        as_of_date="2026-12-06",
    )
    check(
        "W5-no-seg12-bypass",
        any("FLOW_MODEL_RETIRED_2026_12_05" in e for e in errs11_s12),
        f"errs={errs11_s12}",
    )

    # 5. Unknown Veo / Omni rejected
    errs_veo_unk, _ = guards.validate_flow_segment_rule(
        "segment_03", "Veo 3.1 Pro", "Frames", 6.0, as_of_date="2026-11-27"
    )
    errs_omni_unk, _ = guards.validate_flow_segment_rule(
        "segment_04", "Omni 2.0", "Frames", 6.0, as_of_date="2026-11-27"
    )
    check(
        "W5-unknown-veo-omni-blocked",
        any("FLOW_UNKNOWN_VEO_MODEL" in e for e in errs_veo_unk)
        and any("FLOW_UNKNOWN_OMNI_MODEL" in e for e in errs_omni_unk),
        f"veo={errs_veo_unk}, omni={errs_omni_unk}",
    )

    # 6. flow_plan_builder alias mapping
    check(
        "W5-alias-map",
        fpb._map_model_alias("Omni Flash 1.1") == "omni-flash"
        and fpb._map_model_alias("omni-1.1-flash") == "omni-flash"
        and fpb._map_model_alias("omni-1.2") == "omni-1.2-flash"
        and fpb._map_model_alias("Veo 3.1 Pro") == ""
        and fpb._map_model_alias("Omni 2.0") == "",
        "alias map exact",
    )

    # 7. verify_script_alignment surfaces sunset_warnings on 2026-11-27
    with tempfile.TemporaryDirectory() as td:
        proj = Path(td) / "proj"
        wk = proj / "中间文件" / "在制工作区" / "第01集"
        an = proj / "中间文件" / "原片分析" / "第01集"
        ep = proj / "分集" / "第01集"
        for d in (wk, an, ep):
            d.mkdir(parents=True, exist_ok=True)
        (an / "cuts.csv").write_text(
            "segment,shot,start_sec,end_sec,duration_sec,gen_duration_sec,model_route,video_mode,scene\n"
            "segment_01,镜头01,0.000,6.000,6.000,6,omni-flash,Frames,书房\n",
            encoding="utf-8-sig",
        )
        (ep / "第01集_视频提示词.md").write_text(
            "### segment_01 (0.0s-6.0s)\n- Model: omni-flash | Frames | 6s\n- Scene: 书房\n- Prompt: Static shot, lips firmly closed.\n",
            encoding="utf-8",
        )
        res_before = batch_ops.verify_script_alignment(
            project_root=proj, episode="第01集", as_of_date="2026-11-27"
        )
        res_after = batch_ops.verify_script_alignment(
            project_root=proj, episode="第01集", as_of_date="2026-12-05"
        )
        check(
            "W5-verify-alignment-sunset-warnings",
            bool(res_before.get("sunset_warnings"))
            and any("SUNSET_WARN_2026_12_05" in w for w in res_before.get("sunset_warnings", []))
            and not res_after.get("ok")
            and any("FLOW_MODEL_RETIRED_2026_12_05" in e for e in res_after.get("errors", [])),
            f"before_warns={res_before.get('sunset_warnings')}, after_ok={res_after.get('ok')}",
        )


def test_w4_anime_1k() -> None:
    prof = v42_qc.P4_PROFILES["anime_1k"]
    bp_txt = (SCRIPTS_DIR / "vsr_pipeline" / "batch_processor.py").read_text(encoding="utf-8")
    check(
        "W4-anime-1k-passthrough",
        prof.get("passthrough_1080p") is True and 'p4_profile in ("live_1k", "anime_1k")' in bp_txt,
        f"passthrough_1080p={prof.get('passthrough_1080p')}",
    )


def test_w8_english_dialogue_native_skip() -> None:
    with tempfile.TemporaryDirectory() as td:
        proj = Path(td) / "proj_w8"
        ep = proj / "分集" / "第01集"
        wk = proj / "中间文件" / "在制工作区" / "第01集"
        rec = proj / "中间文件" / "索引与制作记录"
        for d in (ep, wk, rec):
            d.mkdir(parents=True, exist_ok=True)
        (rec / "角色改名与音色映射.json").write_text(
            json.dumps({"characters": [{"role_id": "角色01", "new_name": "沈惊鸿"}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        (ep / "第01集_视频提示词.md").write_text(
            "## segment_01 | 0–6秒 | Omni Flash 1.2 | Ingredients | 6s | SKIP_FLOW_OMNI_NATIVE\n"
            "镜头01 (0.0s-6.0s)\n"
            '沈惊鸿 speaks in clear Mandarin Chinese: "这件事绝不能泄露。"\n',
            encoding="utf-8",
        )
        items = batch_ops._extract_episode_dialogue_items(
            proj, "第01集", [{"role_id": "角色01", "new_name": "沈惊鸿"}]
        )
        check(
            "W8-m-en-dlg-respects-omni-native",
            len(items) == 1
            and items[0]["needs_lipsync"] is False
            and items[0]["skip_single_wav"] is True
            and items[0]["preset_file_name"] == "SKIP_FLOW_OMNI_NATIVE",
            f"items={items}",
        )


def test_p6_mandatory_fixes() -> None:
    # P6-1: _validate_v3_video_segments & verify_script_alignment(v3=True) with retiring model -> no NameError, returns warnings
    with tempfile.TemporaryDirectory() as td:
        proj = Path(td) / "proj_v3"
        wk = proj / "中间文件" / "在制工作区" / "第01集"
        an = proj / "中间文件" / "原片分析" / "第01集"
        ep = proj / "分集" / "第01集"
        for d in (wk, an, ep):
            d.mkdir(parents=True, exist_ok=True)
        (an / "cuts.csv").write_text(
            "segment,shot,start_sec,end_sec,duration_sec,gen_duration_sec,model_route,video_mode,scene\n"
            "segment_01,镜头01,0.000,6.000,6.000,6,Omni Flash 1.1,Frames,书房\n",
            encoding="utf-8-sig",
        )
        md_v3 = (
            "## segment_01 | 0–6秒 | Omni Flash 1.1 | Frames | 6s\n"
            "镜头01：0-6.0秒\n"
            "固定机位中景，身着玄青长衫的沈惊鸿缓步转身推开木窗，室外风声与落叶沙沙SFX音效渐入。\n"
        )
        (ep / "第01集_视频提示词.md").write_text(md_v3, encoding="utf-8")
        res_v3_before = batch_ops.verify_script_alignment(
            project_root=proj, episode="第01集", v3=True, as_of_date="2026-11-27"
        )
        res_v3_after = batch_ops.verify_script_alignment(
            project_root=proj, episode="第01集", v3=True, as_of_date="2026-12-05"
        )
        v3_errs_direct, v3_warns_direct = batch_ops._validate_v3_video_segments(
            [{"segment": "segment_01", "shot": "镜头01", "duration_sec": "6", "gen_duration_sec": "6", "model_route": "Omni Flash 1.1", "video_mode": "Frames"}],
            md_v3,
            as_of_date="2026-11-27",
        )
        check(
            "P6-1-v3-sunset-no-nameerror",
            bool(v3_warns_direct)
            and any("SUNSET_WARN_2026_12_05" in w for w in v3_warns_direct)
            and any("SUNSET_WARN_2026_12_05" in w for w in res_v3_before.get("sunset_warnings", []))
            and not res_v3_after.get("ok")
            and any("FLOW_MODEL_RETIRED_2026_12_05" in e for e in res_v3_after.get("errors", [])),
            f"direct_warns={len(v3_warns_direct)}, before_warns={len(res_v3_before.get('sunset_warnings', []))}, after_ok={res_v3_after.get('ok')}",
        )

    # P6-2: classify_flow_model & _map_model_alias handle v1.2/v1.1 and tight durations (11s/12s)
    c_v12 = guards.classify_flow_model("Omni Flash v1.2")
    c_v11 = guards.classify_flow_model("Omni Flash v1.1")
    c_11s = guards.classify_flow_model("Omni 11s")
    c_12s = guards.classify_flow_model("Omni 12s")
    c_f12s = guards.classify_flow_model("omni flash 12s")
    c_f12zh = guards.classify_flow_model("Omni Flash 12 秒")
    c_12_11s = guards.classify_flow_model("Omni Flash 1.2 11s")
    c_v12_12s = guards.classify_flow_model("Omni Flash v1.2 (12s)")
    c_flow_o12 = guards.classify_flow_model("Flow_Omni12_Flash_Ingredients_10s")
    c_flow_o11 = guards.classify_flow_model("Flow_Omni11_Flash_8s")
    c_flow_of = guards.classify_flow_model("Flow_Omni_Flash_8s")
    check(
        "P6-2-classify-and-alias-regex",
        c_v12["is_omni_12"] and not c_v12["is_omni_11"]
        and c_v11["is_omni_11"] and not c_v11["is_omni_12"]
        and c_11s["is_omni_unknown"] and not c_11s["is_omni_11"]
        and c_12s["is_omni_unknown"] and not c_12s["is_omni_12"]
        and c_f12s["is_omni_11"] and not c_f12s["is_omni_12"]
        and c_f12zh["is_omni_11"] and not c_f12zh["is_omni_12"]
        and c_12_11s["is_omni_12"] and not c_12_11s["is_omni_11"]
        and c_v12_12s["is_omni_12"] and not c_v12_12s["is_omni_11"]
        and c_flow_o12["is_omni_12"] and not c_flow_o12["is_omni_11"]
        and c_flow_o11["is_omni_11"] and not c_flow_o11["is_omni_12"]
        and c_flow_of["is_omni_11"] and not c_flow_of["is_omni_12"]
        and fpb._map_model_alias("Omni Flash v1.2") == "omni-1.2-flash"
        and fpb._map_model_alias("Omni Flash v1.1") == "omni-flash"
        and fpb._map_model_alias("omni flash 12s") == "omni-flash"
        and fpb._map_model_alias("Omni 11s") == ""
        and fpb._map_model_alias("Omni 12s") == ""
        and fpb._map_model_alias("Flow_Omni12_Flash_Ingredients_10s") == "omni-1.2-flash"
        and fpb._map_model_alias("Flow_Omni11_Flash_8s") == "omni-flash"
        and fpb._map_model_alias("Flow_Omni_Flash_8s") == "omni-flash",
        f"flow_o12={fpb._map_model_alias('Flow_Omni12_Flash_Ingredients_10s')}, flow_o11={fpb._map_model_alias('Flow_Omni11_Flash_8s')}, f12s={fpb._map_model_alias('omni flash 12s')}",
    )

    # P6-2c: End-to-end without cuts.csv: phase3-pack -> build_flow_plan must succeed
    def _write_tiny_png(dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        raw = b"\x00\xff\xff\xff"
        def _chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
        png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")
        dst.write_bytes(png)

    with tempfile.TemporaryDirectory() as td:
        proj_e2e = Path(td) / "proj_e2e_nocuts"
        ep_e = proj_e2e / "分集" / "第01集"
        kf_e = ep_e / "首尾及关键帧"
        kf_e.mkdir(parents=True, exist_ok=True)
        _write_tiny_png(kf_e / "segment_01_镜头01_首帧.png")
        (ep_e / "第01集_视频提示词.md").write_text(
            "## segment_01 | 0–10秒 | Omni Flash 1.2 | Ingredients | SKIP_FLOW_OMNI_NATIVE\n"
            "镜头01：0-5.0秒\n"
            "镜头02：5.0-10.0秒\n"
            "```text\n"
            "[SHOT 1 (0.0s - 5.0s)]: Slow dolly-in medium shot inside a quiet wooden study room. "
            "Shen Jinghong in a dark navy robe turns toward the window and pauses in thought. "
            "[Native Spoken Dialogue]: Shen Jinghong speaks in clear Mandarin Chinese: \"此事不可操之过急。\"\n"
            "[SHOT 2 (5.0s - 10.0s)]: Static close-up on Shen Jinghong's eyes as distant wind rustles bamboo leaves outside, "
            "natural room ambience and soft wind SFX.\n"
            "```\n",
            encoding="utf-8",
        )
        ns = argparse.Namespace(
            project_root=str(proj_e2e),
            episode="第01集",
            mode="auto",
            flow_only=True,
            skip_audio=True,
        )
        cloud_pipeline.cmd_phase3_pack(ns)
        manifest_p = proj_e2e / "中间文件" / "在制工作区" / "第01集" / "第三棒_视频推流投喂总表.json"
        man_data = json.loads(manifest_p.read_text(encoding="utf-8")) if manifest_p.exists() else {}
        eng_ch = (man_data.get("segments") or [{}])[0].get("engine_channel", "")
        plan = fpb.build_flow_plan(proj_e2e, "第01集", as_of_date="2026-11-27")
        job0 = (plan.get("jobs") or [{}])[0]
        check(
            "P6-2c-e2e-nocuts-phase3-pack-to-build-flow-plan",
            (not (proj_e2e / "中间文件" / "原片分析" / "第01集" / "cuts.csv").exists())
            and eng_ch == "Flow_Omni12_Flash_Ingredients_10s"
            and plan.get("ok") is True
            and job0.get("status") == "READY"
            and job0.get("model_alias") == "omni-1.2-flash",
            f"eng_ch={eng_ch}, plan_ok={plan.get('ok')}, status={job0.get('status')}, model_alias={job0.get('model_alias')}, errs={plan.get('errors')}",
        )

    # P6-2b: flow_plan_builder passes unrounded float gen_dur_f (8.04 must be caught!)
    errs_804, _ = guards.validate_flow_segment_rule("segment_01", "Veo 3.1 Lite", "Frames", 8.04, as_of_date="2026-11-27")
    fpb_txt = (SCRIPTS_DIR / "flow_plan_builder.py").read_text(encoding="utf-8")
    check(
        "P6-2b-unrounded-gen-dur-validation",
        bool(errs_804) and "gen_dur=float(gen_dur_f)," in fpb_txt,
        f"errs_804={errs_804}",
    )

    # P6-3: cloud_pipeline OSError guards + _detect_workstation_root never returns skill source dir
    ws_root = cloud_pipeline._detect_workstation_root()
    skill_dir = (SCRIPTS_DIR.parent).resolve()
    ws_ok = (ws_root != skill_dir) and (".agents/skills/video-recreation" not in str(ws_root).replace("\\", "/").lower())
    try:
        p_ws1 = cloud_pipeline.resolve_ws_path("/content/drive/MyDrive/短剧复刻工作站/01_在制项目库/demo")
        p_ws2 = cloud_pipeline.resolve_ws_path("/nonexistent_forbidden_root/file.mp4")
        p_cp = batch_ops._find_cloud_pipeline_script()
        no_oserror = bool(p_ws1 and p_ws2 and p_cp)
    except OSError as exc:
        no_oserror = False
        p_ws1 = str(exc)
    check(
        "P6-3-oserror-and-no-skill-fallback",
        ws_ok and no_oserror,
        f"ws_root={ws_root}, skill_dir={skill_dir}, p_ws1={p_ws1}",
    )

    # P6-4: Single-source workspace rule (3-backend gate + valid clean-image-prompts target; global duplicate removed)
    ws_rule = Path(__file__).resolve().parents[4] / ".agents/rules/image-generation-quality.md"
    ws_txt = ws_rule.read_text(encoding="utf-8")
    l5_ok = ("`local`" in ws_txt and "`codex`" in ws_txt and "`flow`" in ws_txt and "默认使用内置生图工具" not in ws_txt and "trigger: model_decision" in ws_txt)
    l39_ok = Path(__file__).resolve().parents[4] / ".agents/skills/character-scene-style/references/clean-image-prompts.md".exists() and not (Path.home() / r".gemini\config\rules\image-generation-quality.md").exists()
    check("P6-4-global-rule-synced-and-valid", l5_ok and l39_ok, f"l5_ok={l5_ok}, l39_ok={l39_ok}")

    # P6-5: 视频提示词编写规则 §4.5 (split into prompt-03-seedance-advanced-and-acting.md) removes prompt-body @图片 中的角色 examples
    vp_refs_dir = Path(__file__).resolve().parents[4] / ".agents/skills/character-scene-style/references"
    vp_split = vp_refs_dir / "prompt-03-seedance-advanced-and-acting.md"
    vp_rule = (vp_split if vp_split.is_file() else vp_refs_dir / "视频提示词编写规则.md").read_text(encoding="utf-8")
    sec45_m = re.search(r"### 4\.5 .*?(?=### 4\.6 )", vp_rule, flags=re.S)
    sec45 = sec45_m.group(0) if sec45_m else ""
    check(
        "P6-5-sec45-no-at-image-body-examples",
        bool(sec45) and ("@图片 中的角色" not in sec45) and ("@图片3" not in sec45),
        f"sec45_len={len(sec45)}",
    )

    # P6-6: _extract_episode_dialogue_items .xlsx & 字幕时间轴.csv fallback recognize native speech via cuts.csv + md branch fixes
    with tempfile.TemporaryDirectory() as td:
        # 6a: 字幕时间轴.csv + cuts.csv
        proj_csv = Path(td) / "proj_csv"
        ep_c = proj_csv / "分集" / "第01集"
        an_c = proj_csv / "中间文件" / "原片分析" / "第01集"
        ep_c.mkdir(parents=True, exist_ok=True)
        an_c.mkdir(parents=True, exist_ok=True)
        (an_c / "cuts.csv").write_text(
            "segment,shot,start_sec,end_sec,duration_sec,gen_duration_sec,model_route,video_mode,scene\n"
            "segment_01,镜头01,0,6,6,6,Omni Flash 1.2,Ingredients,书房\n"
            "segment_02,镜头02,6,12,6,6,Seedance 2.0,Frames,长廊\n"
            "segment_03,镜头03,12,18,6,6,Veo 3.1 Lite,Frames,庭院\n",
            encoding="utf-8-sig",
        )
        (ep_c / "第01集_字幕时间轴.csv").write_text(
            "segment,shot,时间,人物,内容\n"
            "segment_01,镜头01,00:00.0 --> 00:02.5,沈惊鸿,此事当真？\n"
            "segment_02,镜头02,00:06.0 --> 00:08.5,沈惊鸿,绝无虚言。\n"
            "segment_03,镜头03,00:12.0 --> 00:14.5,沈惊鸿(心声),不能打草惊蛇。\n",
            encoding="utf-8-sig",
        )
        items_csv = batch_ops._extract_episode_dialogue_items(
            proj_csv, "第01集", [{"role_id": "角色01", "new_name": "沈惊鸿"}]
        )
        csv_ok = (
            len(items_csv) == 3
            and items_csv[0]["needs_lipsync"] is False and items_csv[0]["skip_single_wav"] is True and items_csv[0]["preset_file_name"] == "SKIP_FLOW_OMNI_NATIVE"
            and items_csv[1]["needs_lipsync"] is False and items_csv[1]["skip_single_wav"] is True and items_csv[1]["preset_file_name"] == "SKIP_JIMENG_NATIVE"
            and items_csv[2]["needs_lipsync"] is False and items_csv[2]["skip_single_wav"] is False
        )

        # 6b: .xlsx + cuts.csv
        xlsx_ok = False
        try:
            import openpyxl

            proj_x = Path(td) / "proj_xlsx"
            ep_x = proj_x / "分集" / "第01集"
            an_x = proj_x / "中间文件" / "原片分析" / "第01集"
            ep_x.mkdir(parents=True, exist_ok=True)
            an_x.mkdir(parents=True, exist_ok=True)
            (an_x / "cuts.csv").write_text(
                "segment,shot,start_sec,end_sec,duration_sec,gen_duration_sec,model_route,video_mode,scene\n"
                "segment_01,镜头01,0,6,6,6,Omni Flash v1.2,Ingredients,书房\n"
                "segment_02,镜头02,6,12,6,6,jimeng,Frames,长廊\n",
                encoding="utf-8-sig",
            )
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.append(["片段", "镜号", "说话人", "台词", "时长", "情绪"])
            ws.append(["segment_01", "镜头01", "沈惊鸿", "全按计划行事。", 2.5, "沉稳"])
            ws.append(["segment_02", "镜头02", "沈惊鸿", "立刻启程。", 2.0, "果断"])
            wb.save(ep_x / "第01集_分镜头脚本.xlsx")
            items_x = batch_ops._extract_episode_dialogue_items(
                proj_x, "第01集", [{"role_id": "角色01", "new_name": "沈惊鸿"}]
            )
            xlsx_ok = (
                len(items_x) == 2
                and items_x[0]["needs_lipsync"] is False and items_x[0]["skip_single_wav"] is True and items_x[0]["preset_file_name"] == "SKIP_FLOW_OMNI_NATIVE"
                and items_x[1]["needs_lipsync"] is False and items_x[1]["skip_single_wav"] is True and items_x[1]["preset_file_name"] == "SKIP_JIMENG_NATIVE"
            )
        except ImportError:
            xlsx_ok = True  # skip only if openpyxl absent

        # 6c: md branch: lowercase jimeng + Veo with "no native speech" must NOT trigger omni native
        proj_m = Path(td) / "proj_md"
        ep_m = proj_m / "分集" / "第01集"
        ep_m.mkdir(parents=True, exist_ok=True)
        (ep_m / "第01集_视频提示词.md").write_text(
            "## segment_01 | 0–6秒 | jimeng | 6s\n"
            "镜头01：0-6.0秒\n"
            "台词：1.0-3.0s沈惊鸿 [冷静]：收网。\n\n"
            "## segment_02 | 0–6秒 | Veo 3.1 Lite | Frames | 6s\n"
            "镜头02：0-6.0秒 (no native speech)\n"
            '沈惊鸿 speaks in clear Mandarin Chinese: "旧版测试。"\n',
            encoding="utf-8",
        )
        items_m = batch_ops._extract_episode_dialogue_items(
            proj_m, "第01集", [{"role_id": "角色01", "new_name": "沈惊鸿"}]
        )
        md_ok = (
            len(items_m) == 2
            and items_m[0]["preset_file_name"] == "SKIP_JIMENG_NATIVE" and items_m[0]["needs_lipsync"] is False
            and items_m[1]["preset_file_name"] == "" and items_m[1]["needs_lipsync"] is True
        )
        check(
            "P6-6-fallback-xlsx-csv-and-md-native-detect",
            csv_ok and xlsx_ok and md_ok,
            f"csv_ok={csv_ok}, xlsx_ok={xlsx_ok}, md_ok={md_ok}",
        )

    # P6-light: release parity on key scripts (enforced when --check-release-parity) + anime_1k label & batch_processor preset
    rel_override = None
    for idx_arg, val_arg in enumerate(sys.argv[1:], 1):
        if val_arg == "--release-dir" and idx_arg + 1 < len(sys.argv):
            rel_override = Path(sys.argv[idx_arg + 1])
        elif val_arg.startswith("--release-dir="):
            rel_override = Path(val_arg.split("=", 1)[1])
    if rel_override is not None:
        rel_root = rel_override
    else:
        try:
            import sop_registry as _sop_reg
            rel_root = Path(__file__).resolve().parents[4] / "release" / _sop_reg.get_release_dir_name()
        except Exception:
            rel_root = Path(__file__).resolve().parents[4] / "release/antigravity-skills-v47"
    rel_scripts = rel_root / ".agents" / "skills" / "video-recreation" / "scripts"
    parity_files = ["flow_project_index.py", "batch_ops.py", "v41_batch_guards.py", "flow_plan_builder.py", "cloud_pipeline.py", "v41_cloud_engines.py"]
    mismatches = []
    for fn in parity_files:
        src_f = SCRIPTS_DIR / fn
        dst_f = rel_scripts / fn
        if not dst_f.is_file():
            mismatches.append(f"{fn}(missing)")
            continue
        h1 = hashlib.sha256(src_f.read_bytes()).hexdigest()
        h2 = hashlib.sha256(dst_f.read_bytes()).hexdigest()
        if h1 != h2:
            mismatches.append(fn)
    ce_txt = (SCRIPTS_DIR / "v41_cloud_engines.py").read_text(encoding="utf-8")
    bp_txt = (SCRIPTS_DIR / "vsr_pipeline" / "batch_processor.py").read_text(encoding="utf-8")
    enforce_parity = ("--check-release-parity" in sys.argv)
    parity_ok = (len(mismatches) == 0) if enforce_parity else True
    check(
        "P6-light-release-parity-and-anime1k-labels",
        parity_ok
        and 'eff_prof in ("live_1k", "anime_1k")' in ce_txt
        and 'preset_req in ("live", "anime")' in bp_txt,
        f"release={rel_root.name}, mismatches={mismatches}, enforce_release_parity={enforce_parity}",
    )


def test_markdown_links() -> None:
    link_re = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
    broken: list[str] = []
    roots = [
        Path(r"<WORKSPACE_ROOT>\.agents"),
        (Path.home() / r".gemini\config\skills\image-style-reference"),
        (Path.home() / r".gemini\config\rules"),
    ]
    for root in roots:
        if not root.exists():
            continue
        for md in root.rglob("*.md"):
            txt = md.read_text(encoding="utf-8", errors="ignore")
            # strip fenced code blocks
            txt = re.sub(r"```.*?```", "", txt, flags=re.S)
            for idx, line in enumerate(txt.splitlines(), 1):
                # strip inline code
                clean_line = re.sub(r"`[^`]*`", "", line)
                for m in link_re.finditer(clean_line):
                    tgt = m.group(1).strip()
                    if not tgt or tgt.startswith(("http://", "https://", "mailto:", "#")):
                        continue
                    if tgt.startswith("file:///"):
                        fp = Path(unquote(tgt[len("file:///"):]).split("#", 1)[0])
                        if not fp.exists():
                            broken.append(f"{md}:{idx} -> {tgt} (missing file={fp})")
                        continue
                    tgt_path = tgt.split("#", 1)[0].strip()
                    if not tgt_path:
                        continue
                    resolved = (md.parent / tgt_path).resolve()
                    if not resolved.exists():
                        broken.append(f"{md}:{idx} -> {tgt} (resolved={resolved})")
    check(
        "ALL-markdown-relative-and-file-links",
        len(broken) == 0,
        f"broken_count={len(broken)}" + (f" sample={broken[:5]}" if broken else ""),
    )


def main() -> None:
    test_w5_retirement_and_aliases()
    test_w4_anime_1k()
    test_w8_english_dialogue_native_skip()
    test_p6_mandatory_fixes()
    test_markdown_links()
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    total = len(CHECKS)
    print(f"\n=== TARGETED FIX VERIFY SUMMARY: {passed}/{total} PASSED ===", flush=True)
    if passed != total:
        sys.exit(1)


if __name__ == "__main__":
    main()
