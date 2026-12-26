#!/usr/bin/env python3
"""Kids Science Script (12x15s) Audit & Master-Sync Tool.

Single source of truth for both `kids-science-script` and `anime-s1-script` Antigravity skills.
Thin CLI/import wrappers under those skills forward directly to this module.
Zero third-party dependencies (Python 3.8+ standard library only).

Usage:
  python audit_and_sync.py audit "<project_dir>"
  python audit_and_sync.py sync  "<project_dir>"
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple


DEFAULT_CONFIG = {
    "protagonist": "示例主角A",
    "mascot": "示例吉祥物小问",
    "mascot_short": "小问",
    "team_callers": ["示例主角A"],
    "s04_tail": "快请出小精灵猜猜看！",
    "s04_tail_v2": "让我们请出——{mascot}！",
    "s05_call_template": "到底是哪个呢？让我们请出——{mascot}！",
    "s05_prompt_prefix": "小朋友，你觉得",
    "s05_prompt_mid": "呢？大声说出来！",
    "s05_require_abc_spoken": True,
    "normal_min_chars": 20,
    "normal_max_chars": 55,
    "s05_max_chars": 56,
    "s05_prefer_chars": 52,
    "pure_head_mascot": True,
    "exempt_long_segments": ["EP01 S12"],
    "exempt_silent_segments": ["EP09 S09"],
    "stale_patterns": [
        ("旧思考墙称呼", r"思考墙|问号墙|墙面思考"),
        ("纯单头禁肢体/旧造型", r"悬停挥手|兜耳|挥舞双小手|挥舞小手|灯泡头|问号天线|水滴身|透明薄翼"),
        ("旧道具/旧场景残留", r"塑料收纳盒|收纳盒|鞋盒|纸箱|拉下护目镜|拉到眼前|推下护目镜|赤脚|光脚|老花镜|飞进我帽"),
        ("旧互动设定残留", r"示例主角假说时刻|今天不做猜谜"),
    ],
    "controversial_patterns": [
        (
            "毒害/生化/爆炸联想词",
            r"毒气球鞋|毒气鞋|毒气弹|防毒|毒气|毒药|剧毒|下毒|投毒|毒死|生化武器|定时炸弹|原子弹|核弹|炸弹|引爆|炸毁",
        ),
        (
            "死亡/暴力/血腥伤害词",
            r"吓死|累死|气死|急死|臭死|笨死|堵死|卡死|锁死|必死|压死|捏死|粘死|贴死|挡死|打死|弄死|杀死|死死|去死|自杀|跳楼|暴打|鲜血|流血|血淋淋",
        ),
        (
            "惊悚/迷信/恐吓词",
            r"闹鬼|鬼敲锣|鬼魂|鬼怪|女鬼|厉鬼|幽灵|妖怪|恐怖|阴森|诅咒|附身",
        ),
        (
            "贬损/霸凌/自我否定词",
            r"笨蛋|白痴|蠢货|傻瓜|傻子|废物|我太笨了|你真笨|你真蠢|滚开|滚出去|闭嘴|讨厌鬼",
        ),
        (
            "低俗排泄/粗话",
            r"臭屁|放屁|拉屎|大便|拉臭臭|撒尿|尿裤子|他妈的|卧槽",
        ),
    ],
    "soft_wording_patterns": [
        ("成人刑侦/网络黑话（建议改童趣词）", r"嫌疑人|实锤|案发现场|审讯|犯人"),
    ],
}

PUNCT_STRIP_RE = re.compile(
    r"[，。！？、：；…—\s《》【】（）\(\)·\-~“”‘’\"'!?,.:;\*\[\]]"
)


def load_config(project_dir: Path, args: argparse.Namespace) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cfg_file = project_dir / ".script_audit.json"
    if cfg_file.exists():
        user_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        cfg.update(user_cfg)
    if args.protagonist:
        cfg["protagonist"] = args.protagonist
    if args.mascot:
        cfg["mascot"] = args.mascot
    if args.mascot_short:
        cfg["mascot_short"] = args.mascot_short
    if args.team_callers:
        cfg["team_callers"] = [s.strip() for s in args.team_callers.split(",") if s.strip()]
    if args.max_chars is not None:
        cfg["normal_max_chars"] = args.max_chars
    if args.s05_max_chars is not None:
        cfg["s05_max_chars"] = args.s05_max_chars
    return cfg


def discover_files(project_dir: Path) -> Tuple[Optional[Path], List[Path], Optional[Path]]:
    md_files = sorted(
        [p for p in project_dir.iterdir() if p.is_file() and p.suffix.lower() == ".md"],
        key=lambda p: p.name,
    )
    bible: Optional[Path] = None
    volumes: List[Path] = []
    master: Optional[Path] = None

    for p in md_files:
        if re.match(r"^00_", p.name):
            bible = p
        elif re.match(r"^\d{2}_", p.name):
            volumes.append(p)
        elif p.name.startswith("完整合集_") or "剧本总稿" in p.name:
            master = p

    return bible, volumes, master


def read_text_and_meta(path: Path) -> Tuple[str, bool, int, int]:
    raw = path.read_bytes()
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig" if has_bom else "utf-8")
    crlf_count = text.count("\r\n")
    lf_only_count = len(re.findall(r"(?<!\r)\n", text))
    return text, has_bom, crlf_count, lf_only_count


def count_spoken_chars(dialogue_line: str) -> int:
    quotes = re.findall(r"“([^”]*)”", dialogue_line)
    spoken = "".join(quotes)
    clean = PUNCT_STRIP_RE.sub("", spoken)
    return len(clean)


def sync_master(project_dir: Path) -> Path:
    bible, volumes, master = discover_files(project_dir)
    ordered = ([bible] if bible else []) + volumes
    if not ordered:
        raise FileNotFoundError(f"未在 {project_dir} 找到 00_*.md 或 01_*.md 分卷文件")

    chunks: List[str] = []
    ep_count = 0
    for p in ordered:
        text, _, _, _ = read_text_and_meta(p)
        norm = re.sub(r"\r?\n", "\r\n", text).rstrip() + "\r\n"
        p.write_bytes(norm.encode("utf-8"))
        chunks.append(norm.rstrip())
        if p in volumes:
            ep_count += len(re.findall(r"(?m)^##\s+第\s*\d+\s*集", norm))

    if master is None:
        master = project_dir / f"完整合集_{ep_count}集剧本总稿.md"

    master_content = "\r\n\r\n---\r\n\r\n".join(chunks) + "\r\n"
    master.write_bytes(master_content.encode("utf-8"))
    return master


def audit_project(project_dir: Path, cfg: dict) -> int:
    bible, volumes, master = discover_files(project_dir)
    ordered = ([bible] if bible else []) + volumes

    errors: List[str] = []
    warnings: List[str] = []

    print(f"=== Kids Science Script Audit: {project_dir} ===")
    if not ordered:
        print("[ERROR] 未找到任何 00_/01_ 编号剧本文件。")
        return 1

    # 1. Encoding, Line Endings & Master Sync
    print("\n[1] 编码、换行符与总稿同步检查")
    master_text = ""
    if master and master.exists():
        master_text, m_bom, _, m_lf = read_text_and_meta(master)
        print(f"  - {master.name} | BOM={m_bom} | LF-only={m_lf} | MASTER")
        if m_bom:
            errors.append(f"总稿包含 UTF-8 BOM: {master.name}")
        if m_lf > 0:
            warnings.append(f"总稿包含 {m_lf} 处纯 LF 换行（建议运行 sync 统一为 CRLF）")
    else:
        errors.append("未找到 完整合集_*剧本总稿.md")

    sync_ok = 0
    for p in ordered:
        txt, has_bom, _, lf_only = read_text_and_meta(p)
        in_master = bool(master_text) and (txt.strip() in master_text)
        if in_master:
            sync_ok += 1
        elif master_text:
            errors.append(f"分卷未同步到总稿: {p.name}")
        if has_bom:
            errors.append(f"分卷包含 UTF-8 BOM: {p.name}")
        if lf_only > 0:
            warnings.append(f"{p.name} 包含 {lf_only} 处纯 LF 换行（建议运行 sync 统一为 CRLF）")
        print(f"  - {p.name} | BOM={has_bom} | LF-only={lf_only} | InMaster={in_master}")

    # 2. Stale / Regression Scan
    print("\n[2] 旧设定残留与禁词扫描")
    stale_hits = 0
    for p in ordered:
        txt, _, _, _ = read_text_and_meta(p)
        lines = txt.splitlines()
        is_bible = (p == bible)
        for idx, line in enumerate(lines, start=1):
            # Skip bible meta-rules that explicitly explain negated constraints or Netflix original column
            if is_bible and (
                "原剧《Ada Twist" in line
                or "Thinking Wall" in line
                or "彻底去掉" in line
                or "严格不戴眼镜" in line
                or "不再另切卧室" in line
            ):
                continue
            for label, pat in cfg["stale_patterns"]:
                if re.search(pat, line):
                    stale_hits += 1
                    msg = f"[{label}] {p.name}:L{idx} -> {line.strip()[:80]}"
                    errors.append(msg)
                    print(f"  ! {msg}")
    if stale_hits == 0:
        print("  - Stale / regression hits: 0 (PASS)")

    # 2B. Controversial / Kid-Safety Wording Scan
    print("\n[2B] 少儿向争议词与儿童友好用词扫描")
    controversial_hits = 0
    soft_hits = 0
    for p in ordered:
        txt, _, _, _ = read_text_and_meta(p)
        lines = txt.splitlines()
        is_bible = (p == bible)
        for idx, line in enumerate(lines, start=1):
            if is_bible and any(
                k in line for k in ("严禁", "禁用", "规避", "零明火", "零剪刀", "不得出现", "反面案例")
            ):
                continue
            for label, pat in cfg.get("controversial_patterns", []):
                m = re.search(pat, line)
                if m:
                    controversial_hits += 1
                    msg = f"[争议词:{label}「{m.group(0)}」] {p.name}:L{idx} -> {line.strip()[:80]}"
                    errors.append(msg)
                    print(f"  ! {msg}")
            for label, pat in cfg.get("soft_wording_patterns", []):
                m = re.search(pat, line)
                if m:
                    soft_hits += 1
                    msg = f"[用词建议:{label}「{m.group(0)}」] {p.name}:L{idx} -> {line.strip()[:80]}"
                    warnings.append(msg)
                    print(f"  ~ {msg}")
    if controversial_hits == 0:
        print("  - Controversial / unsafe kid wording hits: 0 (PASS)")
    if soft_hits == 0:
        print("  - Adult slang / detective metaphor warnings: 0 (PASS)")

    # 3. Episode & Segment Structural Audit
    print("\n[3] 集数、12×15s 结构、S04/S05/S06 固定公式与字数体检")
    protagonist = cfg["protagonist"]
    mascot = cfg["mascot"]
    mascot_short = cfg["mascot_short"]
    callers_pat = "|".join(re.escape(c) for c in cfg["team_callers"])
    expected_call = cfg["s05_call_template"].format(mascot=mascot)

    ep_total = 0
    seg_total = 0
    cast_mascot_ok = 0
    recap_count = 0
    s04_ok = 0
    s05_call_ok = 0
    s05_ding_ok = 0
    s05_abc_ok = 0
    s05_vis_ok = 0
    s05_sfx_ok = 0
    s06_grid_ok = 0
    s05_lengths: List[str] = []
    exempt_set = set(cfg.get("exempt_long_segments", []))
    exempt_silent_set = set(cfg.get("exempt_silent_segments", []))

    for p in volumes:
        txt, _, _, _ = read_text_and_meta(p)
        ep_blocks = [
            b for b in re.split(r"(?m)(?=^##\s+第\s*\d+\s*集)", txt)
            if re.match(r"^##\s+第\s*\d+\s*集", b)
        ]
        for blk in ep_blocks:
            ep_total += 1
            header = blk.splitlines()[0].strip()
            m_ep = re.search(r"第\s*(\d+)\s*集", header)
            ep_num = int(m_ep.group(1)) if m_ep else ep_total
            ep_tag = f"EP{ep_num:02d}"

            m_cast = re.search(r"(?m)^-\s*\*\*出场角色\*\*：.*$", blk)
            cast_line = m_cast.group(0).strip() if m_cast else ""
            if mascot in cast_line:
                cast_mascot_ok += 1
            else:
                errors.append(f"{ep_tag} 出场角色表缺少 {mascot}")

            seg_blocks = [
                sb for sb in re.split(r"(?m)(?=^\*\*【第\s*\d+\s*段)", blk)
                if re.match(r"^\*\*【第\s*\d+\s*段", sb)
            ]
            if len(seg_blocks) != 12:
                errors.append(f"{ep_tag} 分段数={len(seg_blocks)}（应为 12 段）")

            for sb in seg_blocks:
                seg_total += 1
                seg_header = sb.splitlines()[0].strip()
                m_seg = re.search(r"第\s*(\d+)\s*段", seg_header)
                seg_num = int(m_seg.group(1)) if m_seg else 0
                seg_tag = f"{ep_tag} S{seg_num:02d}"

                m_vis = re.search(r"(?m)^-\s*\*\*【画面/动作】\*\*.*$", sb)
                m_dlg = re.search(r"(?m)^-\s*\*\*【对白】\*\*.*$", sb)
                m_sfx = re.search(r"(?m)^-\s*\*\*【音效/互动】\*\*.*$", sb)
                vis = m_vis.group(0).strip() if m_vis else ""
                dlg = m_dlg.group(0).strip() if m_dlg else ""
                sfx = m_sfx.group(0).strip() if m_sfx else ""

                if not vis or not dlg or not sfx:
                    errors.append(f"{seg_tag} 缺少标准三要素行（画面/对白/音效）")

                # Check leaked spoken dialogue inside visual line
                if re.search(r"[\u4e00-\u9fa5]{2,6}（[^）]*）：“[^”]+”|[\u4e00-\u9fa5]{2,6}：“[^”]+”", vis):
                    errors.append(f"{seg_tag} 【画面/动作】疑似混入口播对白: {vis[:80]}")

                if seg_num == 1 and "前情回顾" in seg_header:
                    recap_count += 1

                char_len = count_spoken_chars(dlg)

                if seg_num == 4:
                    s04_tail_v2 = cfg.get("s04_tail_v2", "让我们请出——{mascot}！").format(mascot=mascot)
                    p4_v1 = rf"{re.escape(protagonist)}（?[^”]*?）?：“[^”]*{re.escape(cfg['s04_tail'])}”\s*$"
                    p4_v2 = rf"{re.escape(protagonist)}（?[^”]*?）?：“[^”]*{re.escape(s04_tail_v2)}”\s*$"
                    if re.search(p4_v2, dlg) or re.search(p4_v1, dlg):
                        s04_ok += 1
                    else:
                        errors.append(f"{seg_tag} 尾格引出句未由 {protagonist} 按固定句式收口")
                    if "纯实景" not in vis:
                        warnings.append(f"{seg_tag} 画面建议显式标注“纯实景无卡通图卡”")

                elif seg_num == 5:
                    s05_lengths.append(f"{ep_tag}={char_len}")
                    is_v2_solo = ("直接切偏近景" in vis) or ("A 发光-变暗" in vis) or ("依次发光" in sfx)
                    if is_v2_solo:
                        # V2 formula: S04 already summoned mascot; S05 is pure mascot solo (no duplicate call)
                        s05_call_ok += 1
                    else:
                        p_call = rf"({callers_pat})：“{re.escape(expected_call)}”"
                        if re.search(p_call, dlg):
                            s05_call_ok += 1
                        else:
                            errors.append(f"{seg_tag} S05 固定召唤词与模板不符")

                    s05_mid = cfg.get("s05_prompt_mid", "呢？大声说出来！")
                    p_ding = (
                        rf"{re.escape(mascot)}：“{re.escape(cfg['s05_prompt_prefix'])}"
                        rf"[^”]+{re.escape(s05_mid)}([^”]*)”"
                    )
                    m_ding = re.search(p_ding, dlg)
                    if m_ding:
                        s05_ding_ok += 1
                        after_shout = m_ding.group(1)
                        has_abc_spoken = bool(
                            re.search(
                                r"A[，,、：:\s]*[^”BC]{1,14}[！!，,、；;\s]+B[，,、：:\s]*[^”AC]{1,14}[！!，,、；;\s]+C[，,、：:\s]*[^”]{1,14}",
                                after_shout,
                            )
                        )
                        if has_abc_spoken:
                            s05_abc_ok += 1
                        elif cfg.get("s05_require_abc_spoken", True):
                            errors.append(
                                f"{seg_tag} 画面弹出 A/B/C 图卡但对白未口头念出 A/B/C 选项"
                                f"（儿童无法仅靠无字图卡理解，须补全“A，……！B，……！C，……！”）"
                            )
                    else:
                        errors.append(f"{seg_tag} {mascot} 提问句式与模板不符（需含“{cfg['s05_prompt_prefix']}……{s05_mid}”）")

                    if cfg.get("pure_head_mascot", True):
                        p_vis_v1 = (
                            rf"① 单独.+?(三人|四人)合影中景，(三人|四人)歪头面向镜头齐手迎向左侧；"
                            rf"② 切偏近景（.+?只有{re.escape(mascot)}，无人类），{re.escape(mascot_short)}伴星光从最左侧飞入，.+?环顾.+?；"
                            rf"③ {re.escape(mascot_short)}悬停轻晃闪烁星光，空中“啵啵啵”依次跳出三张圆角卡通图卡（每张卡片下方附带清晰选项标 A / B / C：A .+? / B .+? / C .+?）向观众互动；"
                            rf"④ 三张带下方 A/B/C 选项标的图卡微浮、右上留白 3 秒小闹钟，{re.escape(mascot_short)}凑近俏皮歪头微笑轻晃打节拍倾听。"
                        )
                        p_vis_v2 = (
                            rf"① 直接切偏近景（.+?只有{re.escape(mascot)}，无人类），{re.escape(mascot_short)}伴随“小问！”魔法星光从最左侧飞入，.+?；"
                            rf"② {re.escape(mascot_short)}悬停轻晃闪烁星光，空中“啵啵啵”依次跳出三张圆角卡通图卡（每张卡片下方附带清晰选项标 A / B / C：A .+? / B .+? / C .+?）向观众互动；"
                            rf"③ 切入并锁定固定机位——三张大号 A/B/C 卡片居中横向放大占视觉主位、小{re.escape(mascot_short)}缩小退居底角不占主位，锁定画面配合口播依次呈现 A 发光-变暗 → B 发光-变暗 → C 发光-变暗。"
                        )
                        if re.search(p_vis_v2, vis) or re.search(p_vis_v1, vis):
                            s05_vis_ok += 1
                        else:
                            errors.append(f"{seg_tag} 画面未严格匹配纯单头互动模板（V1 四格或 V2 锁定发光）")
                    else:
                        s05_vis_ok += 1

                    p_sfx_v1 = (
                        r"^\-\s*\*\*【音效/互动】\*\*\s*\*\*【(终极)?问号小精灵互动时刻 · 3 秒留白】\*\*\s*"
                        r"魔法星光“小问！” \+ 弹出图卡“啵啵啵” \+ \*滴、答、滴、叮！\*$"
                    )
                    p_sfx_v2 = (
                        r"^\-\s*\*\*【音效/互动】\*\*\s*\*\*【(终极)?问号小精灵互动时刻 · A/B/C 依次发光】\*\*\s*"
                        r"魔法星光“小问！” \+ 弹出图卡“啵啵啵” \+ A、B、C 卡片依次发光-变暗三声清脆提示音。$"
                    )
                    if re.search(p_sfx_v2, sfx) or re.search(p_sfx_v1, sfx):
                        s05_sfx_ok += 1
                    else:
                        errors.append(f"{seg_tag} 音效节拍与固定模板不符")

                    if char_len > cfg["s05_max_chars"]:
                        errors.append(f"{seg_tag} 对白超上限 ({char_len} > {cfg['s05_max_chars']} 字)")
                    elif char_len > cfg["s05_prefer_chars"]:
                        warnings.append(f"{seg_tag} 对白略偏长 ({char_len} 字，新写建议 ≤ {cfg['s05_prefer_chars']} 字)")

                elif seg_num == 6:
                    if all(tok in vis for tok in ("①", "②", "③", "④")):
                        s06_grid_ok += 1
                    else:
                        warnings.append(f"{seg_tag} 建议显式使用 ①②③④ 写清逐一单镜排查与汇合格")

                if seg_num != 5:
                    min_chars = cfg.get("normal_min_chars", 20)
                    if char_len < min_chars:
                        is_music_seg = (seg_tag in exempt_silent_set) or any(
                            tok in dlg for tok in ("演奏", "纯音乐", "无台词")
                        )
                        msg_short = f"{seg_tag} 对白过短 ({char_len} < {min_chars} 字)，请确认画面关键动作已用语言说清"
                        if is_music_seg:
                            warnings.append(f"{msg_short} [纯演奏/特例豁免]")
                        else:
                            errors.append(msg_short)
                    elif char_len < 28 and re.search(
                        r"弹出|图卡|刷洗|洗鞋|晾晒|涂抹|擦拭|倒进|放进|画出|贴上", vis
                    ):
                        warnings.append(
                            f"{seg_tag} 画面含关键操作/图卡且对白较短 ({char_len} 字)，请人工复核关键动作与具体主语是否已口头说清"
                        )

                    if char_len > cfg["normal_max_chars"]:
                        msg = f"{seg_tag} 对白超 {cfg['normal_max_chars']} 字 ({char_len} 字)"
                        if seg_tag in exempt_set:
                            warnings.append(f"{msg} [已列入定稿豁免]")
                        else:
                            errors.append(msg)

    print(f"  - Master Sync: {sync_ok}/{len(ordered)}")
    print(f"  - Episodes: {ep_total} | Segments: {seg_total} (expected {ep_total * 12})")
    print(f"  - Cast w/ Mascot: {cast_mascot_ok}/{ep_total} | Recaps: {recap_count}")
    print(
        f"  - S04 Lead-in: {s04_ok}/{ep_total} | S05 Call: {s05_call_ok}/{ep_total} | "
        f"S05 Prompt: {s05_ding_ok}/{ep_total} | S05 Spoken A/B/C: {s05_abc_ok}/{ep_total} | "
        f"S05 Vis: {s05_vis_ok}/{ep_total} | S05 SFX: {s05_sfx_ok}/{ep_total} | S06 4-Grid: {s06_grid_ok}/{ep_total}"
    )
    print(f"  - S05 Chars: {', '.join(s05_lengths)}")

    print("\n[4] 结论汇总")
    print(f"  - Hard Errors: {len(errors)}")
    for e in errors:
        print(f"    [ERROR] {e}")
    print(f"  - Warnings/Notes: {len(warnings)}")
    for w in warnings:
        print(f"    [WARN]  {w}")
    print("\n[视听同频人工必查项]")
    print("  1. 关键操作/实验步骤是否全在【对白】里说出口（防无声默演导致小孩子看不懂）")
    print("  2. 科普与因果句的主语对象是否说实（如“运动鞋里”，避免只说“这里/它”）")
    print("  3. S05 三张无字图卡选项是否已按顺序口头念清，且全篇无任何争议词")

    return 1 if errors else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="少儿互动科普短剧（12×15s）剧本自动体检与总稿无损同步工具"
    )
    parser.add_argument(
        "command",
        choices=["audit", "sync"],
        help="audit = 仅执行只读全量体检；sync = 规范化 CRLF/无BOM、无损重建总稿并执行体检",
    )
    parser.add_argument("project_dir", help="剧本项目根目录（包含 00_*.md 与 01_*.md）")
    parser.add_argument("--protagonist", help="覆盖主角名（默认：示例主角A）")
    parser.add_argument("--mascot", help="覆盖吉祥物全称（默认：示例吉祥物小问）")
    parser.add_argument("--mascot-short", help="覆盖吉祥物简称（默认：小问）")
    parser.add_argument("--team-callers", help="覆盖 S05 固定召唤者（默认主角单人），逗号分隔")
    parser.add_argument("--max-chars", type=int, help="普通段对白字数上限（默认：55）")
    parser.add_argument("--s05-max-chars", type=int, help="S05 对白字数硬上限（默认：56）")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    project_dir = Path(args.project_dir).resolve()
    if not project_dir.is_dir():
        print(f"[ERROR] 目录不存在: {project_dir}", file=sys.stderr)
        return 1

    cfg = load_config(project_dir, args)
    if args.command == "sync":
        master_path = sync_master(project_dir)
        print(f"[SYNC] 已统一 UTF-8 无 BOM + CRLF 并无损重建总稿: {master_path}\n")
    return audit_project(project_dir, cfg)


if __name__ == "__main__":
    raise SystemExit(main())
