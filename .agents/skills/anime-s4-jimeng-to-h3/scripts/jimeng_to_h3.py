# -*- coding: utf-8 -*-
"""第四步核心转换器：将第三步产出的即梦 18 槽位提示词（2_视频_SXX.txt）+ series/episode.json
无损转换为 MiniMax-H3 五段式视听提示词，并硬校验打包 manifest.json + comfyui_api_*.json + H3任务核对单.md。

严格纯本地执行，绝不调用 Colab / GPU。

用法：
  python jimeng_to_h3.py "<SERIES目录>" ep01 --profile h200-max --resolution 768p --strict-gray
  python jimeng_to_h3.py "<SERIES目录>" ep01 --keep-custom --strict-gray
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8")

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from make_h3_jobs import (  # noqa: E402
    FPS,
    MAX_H3_SEG_SEC,
    PROFILES,
    RESOLUTIONS,
    TURBO_LORA,
    align_h3_frames,
    build_comfyui_api_graph,
    build_h3_prompt,
    collect_refs,
    fmt_sec,
    grid_name,
    grid_of,
    load_json,
    validate_h3_prompt,
)


def is_pure_gray(path: Path) -> bool:
    with Image.open(path) as raw:
        rgb = raw.convert("RGB")
        r, g, b = rgb.split()
        return ImageChops.difference(r, g).getbbox() is None and ImageChops.difference(g, b).getbbox() is None


def parse_jimeng_18slot(text: str) -> dict[str, Any]:
    """解析第三步 make_prompts.py 输出的标准 18 槽位即梦视频提示词。"""
    raw_lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").splitlines()]
    meta: dict[str, str] = {}
    shots: list[dict[str, str]] = []
    dialogue_lines: list[str] = []
    in_dialogue = False
    cur_shot: dict[str, str] | None = None

    slot_prefixes = (
        "风格：", "人物：", "本段只出场：", "场景：", "空间：",
        "道具连续：", "角色状态：", "驾驶状态：", "比例与景别：",
        "上一段交接：", "背景音效：", "结束状态：", "禁止项：",
    )

    for ln in raw_lines:
        s = ln.strip()
        if not s:
            continue
        if s.startswith("【") and "】" in s and "header" not in meta:
            meta["header"] = s
            continue
        if s.startswith("镜头") and ("｜" in s or "|" in s):
            in_dialogue = False
            cur_shot = {"header": s, "visual": "", "lighting": ""}
            shots.append(cur_shot)
            continue
        if cur_shot is not None and s.startswith("画面："):
            cur_shot["visual"] = s[3:].strip()
            continue
        if cur_shot is not None and (s.startswith("灯光／氛围：") or s.startswith("灯光/氛围：")):
            cur_shot["lighting"] = s.split("：", 1)[1].strip()
            continue
        if s.startswith("台词"):
            cur_shot = None
            in_dialogue = True
            continue
        matched_slot = False
        for pref in slot_prefixes:
            if s.startswith(pref):
                in_dialogue = False
                cur_shot = None
                meta[pref[:-1]] = s[len(pref):].strip()
                matched_slot = True
                break
        if matched_slot:
            continue
        if in_dialogue:
            dialogue_lines.append(s)

    return {"meta": meta, "shots": shots, "dialogue_lines": dialogue_lines}


def scrub_legacy_refs(text: str, num_images: int) -> str:
    """将文本中可能残留的 @图N / @图片N 映射为 <Picture N>（若超界留给 validate_h3_prompt 拦截）。"""
    def repl_img(m: re.Match) -> str:
        return f"<Picture {int(m.group(1))}>"
    def repl_aud(m: re.Match) -> str:
        return f"<Audio {int(m.group(1))}>"
    out = re.sub(r"@图片?\s*(\d+)", repl_img, text)
    out = re.sub(r"@音频\s*(\d+)", repl_aud, out)
    return out


_BOILERPLATE_FORBID_EXACT = {
    "内嵌字幕", "底端对白字幕", "硬字幕", "底端字幕", "白字黑边对白字幕",
    "双语字幕", "字幕条", "屏幕花字", "台词飘字", "报幕字卡", "任何对白中文字幕",
    "画面出现字幕文字", "画面出现字幕", "画面出字幕", "无字幕", "字幕",
    "多余文字标签", "乱码", "水印", "ai生成字样", "平台或工具标识",
    "品牌logo", "logo", "签名", "非要求角标", "二维码",
    "黑白素描或四宫格边框", "黑白素描或宫格边框", "快语速含糊吐字",
    "人物复制", "暗黑阴沉阴影", "写实真人",
}


def dedupe_forbidden_items(raw_forbid: str) -> str:
    """剔除已在固定尾句中声明的通用字幕/水印/边框模板词，仅保留去重后的本段重点禁止项。"""
    if not raw_forbid:
        return ""
    parts = [p.strip().strip("。；;，,、 ") for p in re.split(r"[、，,;；]+", raw_forbid)]
    kept: list[str] = []
    seen: set[str] = set()
    for item in parts:
        if not item:
            continue
        norm = item.lower().replace(" ", "")
        if norm in _BOILERPLATE_FORBID_EXACT:
            continue
        if "字幕" in item and len(item) <= 10:
            continue
        if norm in seen:
            continue
        seen.add(norm)
        kept.append(item)
    return "、".join(kept)


def check_h3_prompt_health(
    prompt_text: str,
    part_tag: str,
    s: dict,
    e: dict,
    part: dict,
    cast_ids: set[str],
    group_ids: set[str],
    scene_ids: str | set[str] | None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """6 项 H3 防串场与单块平衡硬指标门禁（基于 V1 零串场 vs V2 全串场实测基线）。"""
    errors: list[str] = []
    warns: list[str] = []
    lines = [ln.strip() for ln in prompt_text.splitlines() if ln.strip()]
    total_len = len(prompt_text)

    # B1 防字幕头长度
    b1_sub_lines = [ln for ln in lines if ln.startswith("【绝对禁止字幕】")]
    b1_sub_len = sum(len(ln) for ln in b1_sub_lines)

    # B4 空间与连续性约束块（5 独立行，禁止回退单行长段）
    b4_prefixes = (
        "儿童比例与景别：", "本段空间约束：", "本段道具连续：",
        "本段角色状态：", "本段驾驶状态：", "上一段交接：",
    )
    b4_lines = [ln for ln in lines if ln.startswith(b4_prefixes)]
    b4_legacy = [ln for ln in lines if ln.startswith("空间与连续性约束：")]
    b4_len = sum(len(ln) for ln in b4_lines) + sum(len(ln) for ln in b4_legacy)

    # B5 镜头正文块
    b5_prefixes = ("镜头 ", "对白（", "画外音旁白：", "音效与配乐：", "本段对白（")
    b5_len = sum(len(ln) for ln in lines if ln.startswith(b5_prefixes))

    # B7 禁止项尾块
    b7_lines = [ln for ln in lines if ln.startswith("全程全屏24fps")]
    b7_len = sum(len(ln) for ln in b7_lines)

    sub_count = prompt_text.count("字幕")
    b4_ratio = b4_len / max(1, total_len)
    b5_ratio = b5_len / max(1, total_len)
    b7_ratio = b7_len / max(1, total_len)
    b5_b4_ratio = b5_len / max(1, b4_len)

    # 指标 1：跨段实体零泄漏（非本段角色全名 / 非本段群体全名 / 非本段专属场景主名）
    allowed_scenes = {scene_ids} if isinstance(scene_ids, str) else set(scene_ids or ())
    prompt_for_char_check = prompt_text
    for sc in s.get("scenes", []):
        if not allowed_scenes or sc["id"] in allowed_scenes:
            sc_name = (sc.get("name") or "").strip()
            sc_core = sc_name.split("（")[0].strip()
            if sc_name:
                prompt_for_char_check = prompt_for_char_check.replace(sc_name, "")
            if sc_core:
                prompt_for_char_check = prompt_for_char_check.replace(sc_core, "")
    leaks: list[str] = []
    for c in s.get("characters", []):
        if c["id"] not in cast_ids:
            cname = (c.get("name") or "").strip()
            if cname and cname in prompt_for_char_check:
                leaks.append(f"非出场角色:{cname}")
    for g in s.get("groups", []):
        if g["id"] not in group_ids:
            gname = (g.get("name") or "").strip()
            if gname and gname in prompt_for_char_check:
                leaks.append(f"非出场群体:{gname}")
    for sc in s.get("scenes", []):
        if allowed_scenes and sc["id"] not in allowed_scenes:
            sc_core = (sc.get("name") or "").split("（")[0].strip()
            if sc_core and len(sc_core) >= 4 and sc_core in prompt_text:
                leaks.append(f"非本段场景:{sc_core}")
    if leaks:
        errors.append(f"[指标1-跨段泄漏] 命中 {len(leaks)} 处非本段实体: {', '.join(leaks)}")

    # 指标 2：B4 上限 <= 850 字 且占比 <= 25%
    if b4_len > 850 or b4_ratio > 0.25:
        errors.append(f"[指标2-B4超标] B4={b4_len}字 ({b4_ratio*100:.1f}%)，红线 <=850字 且 <=25%")

    # 指标 3：B5/B4 注意力比 >= 1.35x 且 B5 占比 >= 30%
    if b4_len > 0 and (b5_b4_ratio < 1.35 or b5_ratio < 0.30):
        errors.append(
            f"[指标3-注意力倒挂] B5={b5_len}字({b5_ratio*100:.1f}%) / B4={b4_len}字 = {b5_b4_ratio:.2f}x，"
            "红线 >=1.35x 且 B5占比 >=30%"
        )

    # 指标 4：B7 <= 280 字 且占比 <= 8%，全篇「字幕」<= 8 次
    if b7_len > 280 or b7_ratio > 0.085 or sub_count > 8:
        errors.append(
            f"[指标4-B7臃肿] B7={b7_len}字({b7_ratio*100:.1f}%), 全篇'字幕'={sub_count}次，"
            "红线 B7<=280字 / <=8.5% / '字幕'<=8次"
        )

    # 指标 5：单段总字数上限（常规 <=4300；5人以上或高密互动段 B5>=1650 <=5000）
    is_dense = len(cast_ids) >= 5 or b5_len >= 1650
    total_cap = 5000 if is_dense else 4300
    if total_len > total_cap:
        errors.append(f"[指标5-总长超标] TOTAL={total_len}字 > 上限 {total_cap}字")

    # 指标 6：结构与声画必检项（B4 分行、B1 单头 <=190、有声剧角色音色完整）
    if b4_legacy:
        errors.append("[指标6-B4未分行] 仍使用单行'空间与连续性约束：'拼接，应拆为独立行")
    if len(b1_sub_lines) > 1 or b1_sub_len > 190:
        errors.append(f"[指标6-B1防字幕头超长] 行数={len(b1_sub_lines)}, 字数={b1_sub_len}（红线 1 行且 <=190字）")
    if bool(s.get("dialogue", False)):
        chars_by_id = {c["id"]: c for c in s.get("characters", [])}
        missing_voice = [
            chars_by_id[cid]["name"]
            for cid in cast_ids
            if cid in chars_by_id and not (chars_by_id[cid].get("voice_desc") or chars_by_id[cid].get("voice_ref"))
        ]
        if missing_voice:
            warns.append(f"有声剧角色缺少 voice_desc/voice_ref: {missing_voice}")

    metrics = {
        "part": part_tag,
        "total": total_len,
        "total_cap": total_cap,
        "b1_sub": b1_sub_len,
        "b4": b4_len,
        "b4_pct": round(b4_ratio * 100, 1),
        "b5": b5_len,
        "b5_pct": round(b5_ratio * 100, 1),
        "b5_b4": round(b5_b4_ratio, 2),
        "b7": b7_len,
        "b7_pct": round(b7_ratio * 100, 1),
        "sub_cnt": sub_count,
        "leaks": len(leaks),
        "b4_lines": len(b4_lines),
        "pass": len(errors) == 0,
    }
    return metrics, errors, warns


def convert_jimeng_to_h3_text(
    jimeng_text: str,
    s: dict,
    e: dict,
    part: dict,
    shots_cfg: list[dict],
    img_refs: list[dict],
    audio_refs: list[dict],
    groups: list[dict],
    scenes: list[dict],
) -> str:
    """把即梦 18 槽位文本无损转成 MiniMax-H3 五段式视听提示词。"""
    parsed = parse_jimeng_18slot(jimeng_text)
    meta = parsed["meta"]
    jm_shots = parsed["shots"]
    jm_dialogue = parsed["dialogue_lines"]

    board = next(r for r in img_refs if r["kind"] == "board")
    sc_refs = [r for r in img_refs if r["kind"] == "scene"]
    audio_by_name = {a["name"]: a["tag"] for a in audio_refs}

    n = len(shots_cfg)
    rows, cols = grid_of(n)
    order_hint = "左上→右上→左下→右下" if (rows, cols) == (2, 2) else "从左到右、从上到下"

    lines: list[str] = [
        f"根据 {board['tag']}（{rows}行{cols}列{grid_name(n)}分镜故事板，按{order_hint}顺序推进）生成连贯全屏动画视频。",
        f"严格要求：仅借鉴 {board['tag']} 的景别、构图站位、动作节奏与镜头切换，严禁将分镜黑框、白边、宫格分割线或镜头序号渲染进画面。",
        "【绝对禁止字幕】纯无字电影原片画面（clean textless footage, strictly no subtitles, no captions, no hardcoded text, no bottom text bar），所有对白仅通过角色语音与口型演出，严禁在画面底部、顶部或任何位置出现硬字幕、白字黑边字幕、双语字幕、屏幕花字、对白文字条或台词飘字。",
        "",
    ]

    # 2. 角色与音色锚定
    for r in img_refs:
        if r["kind"] == "char":
            v_desc = (r["item"].get("voice_desc") or "").strip().rstrip("。")
            v_desc_hint = f" 声音特征：{v_desc}。" if v_desc else ""
            v_hint = f" 说话音色严格参考 {audio_by_name[r['name']]}。" if r["name"] in audio_by_name else ""
            lines.append(f"{r['tag']} 是角色「{r['name']}」，外形、五官比例与配色必须与参考图严格一致：{r['item']['look']}。{v_desc_hint}{v_hint}")
        elif r["kind"] == "group":
            lines.append(f"{r['tag']} 是群体角色「{r['name']}」的设定图：{r['item']['look']}。")
    for g in groups:
        if not g.get("ref"):
            lines.append(f"群体角色「{g['name']}」：{g['look']}。")
    if meta.get("本段只出场"):
        lines.append(f"本段只出场：{meta['本段只出场']}（严禁其他未出场角色乱入）。")

    # 3. 统一画风、场景与连戏锚点
    style_line = meta.get("风格") or s.get("style", "").strip()
    dialogue_mode = bool(s.get("dialogue", False))
    audio_mode_hint = (
        "中文清晰自然对白（纯语音演出无任何屏幕字幕），说话口型与面部表情严格精准同步，配乐轻快自然。"
        if dialogue_mode
        else "全片无台词，依靠夸张生动的肢体表演、表情和清脆卡通音效推动剧情，画面无任何屏幕字幕。"
    )
    scene_hint = ""
    if sc_refs:
        sc_tags = "、".join(f"{r['tag']}（{r['name']}）" for r in sc_refs)
        scene_hint = f" 场景布景与空间方位严格参考 {sc_tags}。"
    elif scenes:
        scene_hint = f" 场景：{scenes[0]['name']}，{scenes[0]['look']}。"

    lines += ["", f"整体画风与声画模式：{style_line} {audio_mode_hint}{scene_hint}"]

    slot_labels = (
        ("比例与景别", "儿童比例与景别"),
        ("空间", "本段空间约束"),
        ("道具连续", "本段道具连续"),
        ("角色状态", "本段角色状态"),
        ("驾驶状态", "本段驾驶状态"),
        ("上一段交接", "上一段交接"),
    )
    for k, out_label in slot_labels:
        if meta.get(k):
            lines.append(f"{out_label}：{meta[k]}")
    lines.append("")

    # 4. 逐镜时间轴（整合画面 + 灯光／氛围 + 单镜对白/音效）
    t = 0.0
    has_per_shot_dlg = any((sh.get("dialogue") or "").strip() not in ("", "无") for sh in shots_cfg)
    for i, sh in enumerate(shots_cfg, 1):
        dur = float(sh["dur"])
        jm_sh = jm_shots[i - 1] if i - 1 < len(jm_shots) else {}
        visual = jm_sh.get("visual") or sh.get("desc", "")
        lighting = jm_sh.get("lighting") or sh.get("lighting", "")
        seg_txt = f"镜头 {i}（{fmt_sec(t)}-{fmt_sec(t + dur)}秒）：{visual}"
        if lighting:
            seg_txt += f" 灯光氛围：{lighting}"
        lines.append(seg_txt)
        dlg = (sh.get("dialogue") or "").strip()
        if dlg and dlg != "无":
            lines.append(f"对白（精准口型，纯语音演出无字）：{dlg}")
        if sh.get("sfx"):
            lines.append(f"音效与配乐：{sh['sfx']}")
        lines.append("")
        t += dur

    # 若 episode.json 未逐镜写 dialogue，则完整保留即梦段级台词块并绑定口型指令
    if dialogue_mode and not has_per_shot_dlg and jm_dialogue:
        lines.append("本段对白（严格按剧情顺序、仅通过说话人语音与嘴型自然张合各说一次，纯无字画面）：")
        lines.extend(jm_dialogue)
        lines.append("")

    if meta.get("背景音效"):
        lines.append(f"背景音效与配乐：{meta['背景音效']}")
    if meta.get("结束状态"):
        lines.append(f"结束状态：{meta['结束状态']}")

    # 5. 画质与干净度红线（去重收敛至 V1 精炼尾块，避免三层叠罗汉重复污染注意力）
    forbid_clean = dedupe_forbidden_items(meta.get("禁止项", ""))
    tail_line = (
        "全程全屏24fps流畅渲染，纯无字干净画面（no subtitles, no captions, clean textless video），"
        "严禁字幕、文字、水印、Logo、签名或分镜边框。"
    )
    if forbid_clean:
        tail_line += f" 本段重点禁止项：{forbid_clean}。"
    lines += ["", tail_line]

    result = scrub_legacy_refs("\n".join(lines).strip() + "\n", len(img_refs))
    return result


def write_review_sheet(
    ep_dir: Path,
    ep: str,
    manifest: dict,
    warnings_by_part: dict[str, list[str]],
    health_metrics: list[dict[str, Any]] | None = None,
) -> Path:
    lines = [
        f"# {ep.upper()} MiniMax-H3 任务核对单（第四步交付）",
        "",
        f"- **系列**：{manifest['series_title']} | **集号**：`{ep}`",
        f"- **档位与画质**：`{manifest['profile_name']}`（{manifest['profile']['label']}） | 分辨率 `{manifest['resolution']}` | Turbo=`{manifest['use_turbo']}`",
        f"- **任务段数**：{len(manifest['jobs'])} 段 | **Manifest**：`{ep}/h3_jobs/manifest.json`",
        "",
        "| 段号 | 格数 | 目标秒数 | 帧数(24fps) | 实际秒数 | 分辨率 | 参考图映射 | 音色映射 | 缺料数 |",
        "|---|---:|---:|---:|---:|---|---|---|---:|",
    ]
    for j in manifest["jobs"]:
        imgs = " / ".join(f"{r['tag']}:{r['name']}" for r in j["ref_images"])
        auds = " / ".join(f"{a['tag']}:{a['name']}" for a in j["ref_audios"]) or "无"
        lines.append(
            f"| {j['part']} | {j['shots_count']} | {j['duration_sec']:g}s | {j['frame_length']} | "
            f"{j['actual_duration_sec']}s | {j['width']}×{j['height']} | {imgs} | {auds} | {len(j['missing_files'])} |"
        )
    if health_metrics:
        lines += [
            "",
            "## H3 防串场与单块平衡 6 项硬指标体检表",
            "",
            "| 段号 | 总字数/上限 | B4(占比/行数) | B5(占比) | B5/B4 | B7(占比) | 字幕词次 | 跨段泄漏 | 判定 |",
            "|---|---:|---|---:|---:|---|---:|---:|:---:|",
        ]
        for m in health_metrics:
            flag = "✅" if m["pass"] else "❌"
            lines.append(
                f"| {m['part']} | {m['total']}/{m['total_cap']} | {m['b4']} ({m['b4_pct']}%, {m['b4_lines']}行) | "
                f"{m['b5']} ({m['b5_pct']}%) | {m['b5_b4']}x | {m['b7']} ({m['b7_pct']}%) | "
                f"{m['sub_cnt']} | {m['leaks']} | {flag} |"
            )
    if any(warnings_by_part.values()):
        lines += ["", "## 校验提醒", ""]
        for tag, ws in warnings_by_part.items():
            for w in ws:
                lines.append(f"- 段 `{tag}`：{w}")

    lines += [
        "",
        "## 下一步：进入第五步 Google Drive 网盘上传（`anime-s5-drive-upload`）",
        "",
        "确认上方映射与 `h3_jobs/custom_h3_prompt_*.txt` 无误后，先执行第五步上传素材与 `manifest.json` 到 Google Drive 并做远端核验（0 GPU）：",
        "",
        "```powershell",
        'python "<WORKSPACE_ROOT>\\.agents\\skills\\anime-s5-drive-upload\\scripts\\upload_to_gdrive.py" `',
        f'  "{ep_dir.parent}" "{ep}"',
        "```",
        "",
        "上传校验通过后，进入第六步 Colab 生视频（`anime-s6-colab-video`，自动命中第五步回执免重复上传）：",
        "",
        "```powershell",
        'powershell -ExecutionPolicy Bypass -File "<WORKSPACE_ROOT>\\.agents\\skills\\anime-s6-colab-video\\scripts\\run_colab_cli.ps1" `',
        f'  -SeriesLocalDir "{ep_dir.parent}" -Episode "{ep}" -Gpu "G4"',
        "```",
        "",
    ]
    out = ep_dir / "H3任务核对单.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="第四步：即梦提示词无损转 MiniMax-H3 提示词并打包 manifest.json（0 GPU）")
    parser.add_argument("series_dir", help="系列目录（含 series.json 与 refs/）")
    parser.add_argument("episode", help="集目录名（如 ep01）")
    parser.add_argument("--profile", choices=list(PROFILES.keys()), default="h200-max")
    parser.add_argument("--resolution", choices=list(RESOLUTIONS.keys()), default="768p")
    parser.add_argument("--ref-size", choices=["match", "max"], default=None)
    parser.add_argument("--turbo", action="store_true", help="启用 4-step Turbo LoRA 快速试节奏")
    parser.add_argument("--seed", type=int, default=None, help="固定随机种子基数")
    parser.add_argument("--keep-custom", action="store_true", help="保留已手改的 h3_jobs/custom_h3_prompt*.txt 不覆盖")
    parser.add_argument("--strict-gray", action="store_true", help="硬校验故事板必须为纯灰 R=G=B PNG")
    parser.add_argument("--allow-over-15s", action="store_true", help="允许超过 15s 截断（默认报错阻断防止截戏）")
    parser.add_argument("--no-health-gate", action="store_true", help="仅告警不阻断 6 项防串场单块平衡门禁（默认硬拦截）")
    args = parser.parse_args()

    series_dir = Path(args.series_dir).expanduser().resolve()
    ep_dir = series_dir / args.episode
    s = load_json(series_dir / "series.json")
    e = load_json(ep_dir / "episode.json")

    parts = e.get("parts") or []
    if not parts:
        sys.exit("❌ episode.json 中缺少 parts")

    ratio = s.get("ratio", "16:9")
    if ratio not in RESOLUTIONS[args.resolution]:
        sys.exit(f"❌ 不支持的画幅 {ratio}，支持: {list(RESOLUTIONS[args.resolution].keys())}")
    width, height = RESOLUTIONS[args.resolution][ratio]

    profile = dict(PROFILES[args.profile])
    ref_image_size = args.ref_size or profile["ref_image_size"]

    out_dir = ep_dir / "h3_jobs"
    out_dir.mkdir(parents=True, exist_ok=True)
    multi = len(parts) > 1
    jobs: list[dict[str, Any]] = []
    warnings_by_part: dict[str, list[str]] = {}
    health_metrics: list[dict[str, Any]] = []
    hard_errors: list[str] = []

    for k, part in enumerate(parts):
        tag = str(part.get("id") or f"S{k + 1:02d}")
        shots = part.get("shots") or []
        seg_dur = sum(float(sh["dur"]) for sh in shots)
        if seg_dur > MAX_H3_SEG_SEC + 0.5 and not args.allow_over_15s:
            hard_errors.append(f"段 {tag} 时长 {fmt_sec(seg_dur)}s 超过 H3 原生 15s 上限，请先拆段（或仅在确认截断时加 --allow-over-15s）")
            continue

        frame_length = align_h3_frames(seg_dur)
        img_refs, audio_refs, _cast, groups, scenes = collect_refs(series_dir, ep_dir, s, e, tag, multi, part=part)

        if args.strict_gray:
            board = next(r for r in img_refs if r["kind"] == "board")
            if board["exists"] and not is_pure_gray(board["path"]):
                hard_errors.append(f"段 {tag} 故事板含彩色像素，请先用 storyboard_ops.py to-gray 锁灰: {board['path']}")

        part_suffix = f"_{tag}" if multi else ""
        custom_path = out_dir / f"custom_h3_prompt{part_suffix}.txt"
        jimeng_path = ep_dir / "prompts" / f"2_视频{part_suffix}.txt"

        if args.keep_custom and custom_path.exists():
            prompt_text = custom_path.read_text(encoding="utf-8").strip() + "\n"
            source_mode = f"custom:{custom_path.name}"
        elif jimeng_path.is_file():
            jm_raw = jimeng_path.read_text(encoding="utf-8")
            prompt_text = convert_jimeng_to_h3_text(jm_raw, s, e, part, shots, img_refs, audio_refs, groups, scenes)
            custom_path.write_text(prompt_text, encoding="utf-8")
            source_mode = f"jimeng:{jimeng_path.name}"
        else:
            part_ctx = dict(e)
            for _k in ("time", "continuity", "scene"):
                if _k in part and part[_k]:
                    part_ctx[_k] = part[_k]
            prompt_text = build_h3_prompt(s, part_ctx, shots, img_refs, audio_refs, groups, scenes)
            custom_path.write_text(prompt_text, encoding="utf-8")
            source_mode = "episode_json_fallback"

        try:
            warns = validate_h3_prompt(prompt_text, len(img_refs), len(audio_refs))
        except ValueError as exc:
            hard_errors.append(f"段 {tag} 提示词硬校验失败: {exc}")
            continue

        p_cast_ids = set(part["cast"] if "cast" in part else e.get("cast", []))
        p_group_ids = set(part["groups"] if "groups" in part else e.get("groups", []))
        p_scene_id = part.get("scene") or e.get("scene")
        p_scene_refs = part.get("scene_refs")
        if p_scene_refs is None:
            p_scene_refs = [part["scene_ref"]] if part.get("scene_ref") else []
        p_allowed_scenes = {x for x in ([p_scene_id] + list(p_scene_refs)) if x}
        h_metric, h_errs, h_warns = check_h3_prompt_health(
            prompt_text, tag, s, e, part, p_cast_ids, p_group_ids, p_allowed_scenes
        )
        health_metrics.append(h_metric)
        warns = list(warns) + h_warns
        if h_errs:
            if args.no_health_gate:
                warns.extend(h_errs)
            else:
                for he in h_errs:
                    hard_errors.append(f"段 {tag} {he}")
                continue
        warnings_by_part[tag] = warns

        seed = (args.seed + k) if args.seed is not None else random.randint(1, 2**31 - 1)
        staged_imgs = [f"h3_{args.episode}{part_suffix}_img{r['idx']}{r['path'].suffix or '.png'}" for r in img_refs]
        staged_auds = [f"h3_{args.episode}{part_suffix}_aud{a['idx']}{a['path'].suffix or '.wav'}" for a in audio_refs]
        output_prefix = f"h3_{args.episode}{part_suffix}"

        api_graph = build_comfyui_api_graph(
            prompt_text=prompt_text,
            width=width,
            height=height,
            frame_length=frame_length,
            ref_image_names=staged_imgs,
            ref_audio_names=staged_auds,
            profile=profile,
            ref_image_size=ref_image_size,
            use_turbo=args.turbo,
            seed=seed,
            output_prefix=output_prefix,
        )

        prompt_file = out_dir / f"h3_prompt{part_suffix}.txt"
        api_file = out_dir / f"comfyui_api{part_suffix}.json"
        prompt_file.write_text(prompt_text, encoding="utf-8")
        api_file.write_text(json.dumps(api_graph, ensure_ascii=False, indent=2), encoding="utf-8")

        missing_files = [str(r["path"]) for r in img_refs if not r["exists"]] + [
            str(a["path"]) for a in audio_refs if not a["exists"]
        ]
        jobs.append({
            "part": tag,
            "episode": args.episode,
            "source_mode": source_mode,
            "shots_count": len(shots),
            "duration_sec": seg_dur,
            "frame_length": frame_length,
            "actual_duration_sec": round(frame_length / FPS, 2),
            "width": width,
            "height": height,
            "fps": FPS,
            "seed": seed,
            "ref_image_size": ref_image_size,
            "use_turbo": args.turbo,
            "ref_images": [
                {
                    "tag": r["tag"],
                    "kind": r["kind"],
                    "name": r["name"],
                    "src_rel": os.path.relpath(r["path"], series_dir).replace("\\", "/"),
                    "staged_name": staged_imgs[i],
                    "exists": r["exists"],
                }
                for i, r in enumerate(img_refs)
            ],
            "ref_audios": [
                {
                    "tag": a["tag"],
                    "name": a["name"],
                    "src_rel": os.path.relpath(a["path"], series_dir).replace("\\", "/"),
                    "staged_name": staged_auds[i],
                    "exists": a["exists"],
                }
                for i, a in enumerate(audio_refs)
            ],
            "missing_files": missing_files,
            "prompt_file": prompt_file.name,
            "api_file": api_file.name,
            "output_prefix": output_prefix,
            "target_clip_rel": f"{args.episode}/clips/{args.episode}{part_suffix}_h3.mp4",
        })

    if hard_errors:
        print("❌ 第四步 H3 转换硬校验失败（已阻断，未写入 manifest.json）：", file=sys.stderr)
        for err in hard_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    manifest = {
        "schema": "ai-anime-h3/v1",
        "series_title": s.get("title", series_dir.name),
        "episode": args.episode,
        "episode_title": e.get("title", args.episode),
        "profile_name": args.profile,
        "profile": profile,
        "use_turbo": args.turbo,
        "turbo_lora": TURBO_LORA if args.turbo else None,
        "resolution": args.resolution,
        "jobs": jobs,
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    sheet_path = write_review_sheet(ep_dir, args.episode, manifest, warnings_by_part, health_metrics=health_metrics)

    total_missing = sum(len(j["missing_files"]) for j in jobs)
    print(f"✅ 第四步转换并封包完成 ({args.profile}, {args.resolution}, ref_size={ref_image_size}): {manifest_path}")
    print(f"📋 核对单: {sheet_path}")
    for j in jobs:
        tags = " / ".join(f"{r['tag']}:{r['name']}" for r in j["ref_images"])
        hm = next((m for m in health_metrics if m["part"] == j["part"]), None)
        hm_str = (
            f" | TOTAL={hm['total']}/{hm['total_cap']} B4={hm['b4']}({hm['b4_lines']}行) "
            f"B5/B4={hm['b5_b4']}x B7={hm['b7']} 字幕={hm['sub_cnt']} 泄漏={hm['leaks']}"
            if hm else ""
        )
        print(f"  - 段 {j['part']} [{j['source_mode']}]: {j['frame_length']}帧 (~{j['actual_duration_sec']}s) | {tags}{hm_str}")
    if total_missing > 0:
        print(f"⚠️ 存在 {total_missing} 处缺失素材，补齐前第五步网盘上传与第六步上云将拒绝执行。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
