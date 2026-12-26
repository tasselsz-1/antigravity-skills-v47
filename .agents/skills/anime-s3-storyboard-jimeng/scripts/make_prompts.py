# -*- coding: utf-8 -*-
"""series.json + episode.json → 即梦画布标准提示词生成器（高连续性参考格式）。

用法：
  python make_prompts.py SERIES sheets                         每个角色 / 群体 / 场景设定图提示词 → SERIES/prompts/
  python make_prompts.py SERIES ep01                           故事板 + 视频提示词 + 合集 + 总控索引 → SERIES/ep01/prompts/
  python make_prompts.py SERIES ep01 panel 3 --part S04        只重出故事板第 3 格（单段集可省略 --part）
  python make_prompts.py SERIES ep01 patch 2-4 --part S04      只补拍第 2–4 格短视频

特性：
1. 全面对齐高连续性视频提示词标准（全片时间段、禁拼声明、@图映射、风格/人物/本段只出场/场景/空间/道具连续/角色状态或驾驶状态/上一段交接、逐镜画面+灯光／氛围、集中台词、背景音效、结束状态、禁止项），自第一行起即可全选直接粘贴至即梦画布。
2. 支持任意段数（单段 15s/30s、或 12 段 × 15s = 3 分钟等）及每段独立 cast/groups/scene/scene_ref/duration；向下兼容无台词旧版 episode.json。
"""
import json
import math
import os
import re
import sys

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8")

MAX_REFS = min(9, int(os.environ.get("JIMENG_MAX_REFS", 9)))
MAX_SEG = 30
CUT = "———————— 以下整段复制 ————————"
GRIDS = {4: (2, 2), 5: (2, 3), 6: (2, 3), 8: (2, 4), 9: (3, 3), 10: (2, 5), 12: (3, 4)}
CN_NUM = {4: "四", 6: "六", 8: "八", 9: "九", 10: "十", 12: "十二"}

IMAGE_CLEAN = (
    "画面干净通透，色块与渐变平滑，轮廓清晰自然，材质细节有序且符合真实尺度；"
    "保留必要的自然纹理，避免脏点、随机颗粒、彩色噪声、暗部噪点、斑驳污渍、压缩伪影、"
    "过度锐化光晕及涂抹感；背景与纯色区域洁净，不额外添加胶片颗粒或砂砾纹理。\n"
    "不出现任何水印、AI 生成字样、平台或工具标识、品牌 Logo、作者签名、角标、二维码"
    "或其他非用户明确要求的标识性元素；故事板仅允许每格左上角必要阿拉伯数字序号，除此无文字。"
)


def image_style(s):
    """保留模板原文；提交的生图正文按本机默认1K去掉分辨率升级修辞。"""
    return re.sub(r"(?i)\b[248]k\b", "1K", s.get("sheet_style", ""))


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def fmt(x):
    return ("%.1f" % float(x)).rstrip("0").rstrip(".")


def mmss(sec):
    total = int(round(float(sec)))
    return f"{total // 60:02d}:{total % 60:02d}"


def grid_of(n):
    if n in GRIDS:
        return GRIDS[n]
    cols = math.ceil(math.sqrt(n))
    return math.ceil(n / cols), cols


def grid_name(n):
    return f"{CN_NUM[n]}宫格" if n in CN_NUM else f"{n}格"


def ensure_period(text):
    t = (text or "").strip()
    if not t:
        return ""
    return t if t[-1] in "。！？…!?." else t + "。"


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text.rstrip() + "\n")
    print("写好了：" + path)


# ---------- 设定图 ----------

def sheets(series_dir, s):
    out = os.path.join(series_dir, "prompts")
    for c in s.get("characters", []):
        exp = "、".join(c.get("expressions") or ["开心", "惊吓", "生气", "委屈", "得意", "思考"])
        pos = "、".join(c.get("poses") or ["站着", "奔跑", "抱东西", "挥手"])
        ne, npos = len(c.get("expressions") or [1] * 6), len(c.get("poses") or [1] * 4)
        body = (
            f"角色设定图，同一个角色的全身三视图（正面、侧面、背面）、{ne} 个不同表情（{exp}）、"
            f"{npos} 个动作姿势（{pos}）和剪影，纯白无底背景，排版干净。\n"
            f"角色：{c['look']}。\n{image_style(s)}\n{IMAGE_CLEAN}"
        )
        head = (
            f"【设定生图｜ImageGen 1K / Google Flow 1K（或用户即梦画布）｜"
            f"比例 {s.get('sheet_ratio') or s.get('ratio', '16:9')}｜下载存成 {c['ref']}】"
        )
        write(os.path.join(out, f"设定_{c['name']}.txt"), f"{head}\n{CUT}\n\n{body}")
    for g in s.get("groups", []):
        if not g.get("ref"):
            continue
        body = (
            f"群体角色设定图：{g['look']}。画出 5 个不同动态姿势，纯白无底背景，外形统一，排版干净。\n"
            f"{image_style(s)}\n{IMAGE_CLEAN}"
        )
        head = (
            f"【设定生图｜ImageGen 1K / Google Flow 1K（或用户即梦画布）｜"
            f"比例 {s.get('sheet_ratio') or s.get('ratio', '16:9')}｜下载存成 {g['ref']}】"
        )
        write(os.path.join(out, f"设定_{g['name']}.txt"), f"{head}\n{CUT}\n\n{body}")
    for sc in s.get("scenes", []):
        if not sc.get("ref"):
            continue
        body = (
            f"场景设定图，画面中没有任何角色：{sc['name']}，{sc['look']}。温馨真实、富有生活烟火气的全景构图（符合现实户型与家具尺寸比例，不画成空旷毛坯展厅），"
            f"遵循表演区与锚点区生态位分离并留出顺畅站位通道，{s.get('style', '')}画面完全干净无任何文字、标签或水印。\n{IMAGE_CLEAN}"
        )
        head = f"【场景生图｜ImageGen 1K / Google Flow 1K（或用户即梦画布）｜比例 {s.get('ratio', '16:9')}｜下载存成 {sc['ref']}】"
        write(os.path.join(out, f"场景_{sc['name']}.txt"), f"{head}\n{CUT}\n\n{body}")


# ---------- 一集 ----------

def pick(items, ids, what):
    by = {x["id"]: x for x in items}
    miss = [i for i in ids if i not in by]
    if miss:
        sys.exit(f"episode.json 里的{what} {miss} 在 series.json 里找不到")
    return [by[i] for i in ids]


def part_tag(k, p):
    return p.get("id") or f"S{k + 1:02d}"


def check_parts(e):
    parts = e["parts"]
    if not parts:
        sys.exit("episode.json 里没有镜头")
    default_per = e["duration"] / len(parts)
    total_all = 0.0
    for k, p in enumerate(parts):
        tag = part_tag(k, p)
        per = float(p.get("duration", default_per))
        total = sum(float(sh["dur"]) for sh in p["shots"])
        if abs(total - per) > 0.01:
            sys.exit(f"第 {tag} 段镜头加起来 {fmt(total)} 秒，应该是 {fmt(per)} 秒")
        if per > MAX_SEG:
            sys.exit(f"第 {tag} 段 {fmt(per)} 秒，超过即梦单次上限 {MAX_SEG} 秒")
        for i, sh in enumerate(p["shots"], 1):
            if float(sh["dur"]) < 2.0:
                sys.exit(f"第 {tag} 段镜头 {i} 只有 {fmt(sh['dur'])} 秒，至少 2 秒，不然动作做不完、画面会碎")
        n = len(p["shots"])
        if n not in GRIDS:
            print(f"提醒：第 {tag} 段 {n} 个镜头排不成常见整齐宫格，建议 4、6 或 9 个")
        total_all += total
    if abs(total_all - float(e["duration"])) > 0.01:
        sys.exit(f"全集各段相加 {fmt(total_all)} 秒，与 episode.json duration={fmt(e['duration'])} 秒不一致")


def refs_for(series_dir, s, e, p, tag, multi, ep_dir_name):
    """按出场顺序排参考图：角色 → 有设定图的群体角色 → 场景参考图 → 故事板（永远最后）。"""
    cast_ids = p.get("cast", e.get("cast", []))
    group_ids = p.get("groups", e.get("groups", []))
    scene_id = p.get("scene", e.get("scene", ""))
    scene_ref_ids = p.get("scene_refs")
    if scene_ref_ids is None:
        scene_ref_ids = [p["scene_ref"]] if p.get("scene_ref") else ([scene_id] if scene_id else [])

    cast = pick(s.get("characters", []), cast_ids, "角色")
    groups = pick(s.get("groups", []), group_ids, "群体角色")
    scenes = pick(s.get("scenes", []), [scene_id] if scene_id else [], "场景")
    ref_scenes = pick(s.get("scenes", []), scene_ref_ids, "参考场景")

    refs = []
    for c in cast:
        refs.append({"kind": "char", "name": c["name"], "file": c["ref"], "item": c})
    for g in groups:
        if g.get("ref"):
            refs.append({"kind": "group", "name": g["name"], "file": g["ref"], "item": g})
    for sc in ref_scenes:
        if sc.get("ref"):
            refs.append({"kind": "scene", "name": sc["name"], "file": sc["ref"], "item": sc})

    if p.get("board"):
        sb_rel = p["board"]
    elif multi:
        sb_rel = f"{ep_dir_name}/storyboards/故事板_{tag}.png"
    else:
        nested = f"{ep_dir_name}/storyboards/故事板.png"
        sb_rel = nested if os.path.isfile(os.path.join(series_dir, nested)) else f"{ep_dir_name}/故事板.png"
    refs.append({"kind": "board", "name": f"{tag}故事板" if multi else "故事板", "file": sb_rel, "item": None})

    if len(refs) > MAX_REFS:
        sys.exit(
            f"第 {tag} 段参考图 {len(refs)} 张，超过上限 {MAX_REFS}。"
            f"请把配角设定图用 `python grid.py grid` 或无底图多人物合一拼成一张，或精简角色。"
        )
    for i, r in enumerate(refs, 1):
        r["n"] = i
        if r["kind"] != "board" and not os.path.exists(os.path.join(series_dir, r["file"])):
            print(f"提醒：[{tag}] {r['file']} 还不存在，生成前请先备齐。")
    return refs, cast, groups, scenes


def storyboard_prompt(s, e, p, refs, groups, scenes, ep_dir_name, tag, multi):
    shots = p["shots"]
    n = len(shots)
    rows, cols = grid_of(n)
    who = "，".join(f"图 {r['n']} 是{r['name']}" for r in refs if r["kind"] in ("char", "group"))
    sc_ref = [r for r in refs if r["kind"] == "scene"]
    place = scenes[0] if scenes else None
    time_str = p.get("time", e.get("time", "白天"))

    lines = [
        f"生成 {s.get('ratio', '16:9')} {grid_name(n)}（{rows} 行 {cols} 列）动画分镜纯黑白铅笔素描草图。"
        f"要求：纯黑白灰阶铅笔线稿（无彩色填充）、线条干净清晰、人物锚点与核心动作明确、"
        f"画面严禁任何中英文字幕/气泡/水印，仅在每格左上角标纯阿拉伯数字序号 1 到 {n}。"
        + (f"角色外形严格参考：{who}。" if who else "")
        + (f"场景空间布局与左右方位严格参考图 {sc_ref[0]['n']}（{sc_ref[0]['name']}），禁止左右镜像。" if sc_ref else ""),
    ]
    if place:
        lines.append(f"全部 {n} 格发生在：{place['name']}（{time_str}）。")
    scale_rule = (p.get("scale_rule") or e.get("scale_rule") or s.get("scale_rule") or "").strip()
    if scale_rule:
        lines.append(f"比例与景别要求：{ensure_period(scale_rule)}")
    extra = [f"{g['name']}：{g['look']}" for g in groups if not g.get("ref")]
    if extra:
        lines.append("；".join(extra) + "。")
    lines.append("")
    for i, sh in enumerate(shots, 1):
        lines.append(f"镜头 {i}：{ensure_period(sh.get('sketch') or sh['desc'])}")
    lines.extend(["", IMAGE_CLEAN])

    sel = "、".join(f"{r['name']}({r['file']})" for r in refs if r["kind"] != "board")
    out_img = [r["file"] for r in refs if r["kind"] == "board"][0]
    title = p.get("title") or e.get("title", "")
    head = (
        f"【故事板生图｜{tag} {title}｜参考图：{sel or '无'}｜比例 {s.get('ratio', '16:9')}｜"
        f"{rows}×{cols}（{n}格）｜输出：{out_img}】"
    )
    return head + "\n" + CUT + "\n\n" + "\n".join(lines)


def build_ref_line(p, refs, n_shots):
    parts = []
    for r in refs:
        if r["kind"] in ("char", "group"):
            parts.append(f"@图{r['n']}：{r['file']}")
        elif r["kind"] == "scene":
            parts.append(f"@图{r['n']}：本段{r['name']}场景参考（{r['file']}）")
        elif r["kind"] == "board":
            parts.append(f"@图{r['n']}：本段{grid_name(n_shots)}故事板（{r['file']}）")
    line = "；".join(parts) + "。"
    extra_note = (p.get("extra_refs_note") or "").strip()
    if extra_note:
        line += ensure_period(extra_note)
    line += "实际上传顺序变化时，按上传顺序调整图号。"
    return line


def build_characters_line(s):
    chunks = []
    for c in s.get("characters", []):
        desc = (c.get("brief") or c.get("look") or "").strip().rstrip("。")
        chunks.append(f"{c['name']}：{desc}。")
    for g in s.get("groups", []):
        desc = (g.get("brief") or g.get("look") or "").strip().rstrip("。")
        chunks.append(f"{g['name']}：{desc}。")
    return "".join(chunks)


def parse_dialogue_lines(p, shots):
    if "lines" in p and p["lines"] is not None:
        out = []
        for item in p["lines"]:
            sp = item["speaker"].strip()
            tx = item["text"].strip().strip("“”")
            out.append(f"{sp}：“{tx}”")
        return out

    out = []
    for sh in shots:
        raw = (sh.get("dialogue") or "").strip()
        if not raw or raw == "无":
            continue
        m = re.match(r"^([^：（(:]+)(?:（[^）]*）)?[：:]\s*(.+)$", raw)
        if m:
            sp = m.group(1).strip()
            tx = m.group(2).strip().strip("“”")
            out.append(f"{sp}：“{tx}”")
        else:
            out.append(raw)
    return out


def video_prompt(s, e, p, shots, refs, cast, groups, scenes, seg_index, seg_start, dur, note=""):
    title = p.get("title") or e.get("title", "")
    n_shots = len(p["shots"])
    header = f"【第{seg_index:02d}段｜{title}｜全片{mmss(seg_start)}—{mmss(seg_start + dur)}｜生成{fmt(dur)}秒】"
    directive = (
        "仅参考故事板的镜头设计、动作和节奏，禁止直接拼接故事板图片，不保留素描或宫格排版，生成真实运动的彩色3D动画。"
        "【绝对禁止字幕】纯无字电影原片画面，所有对白仅通过角色语音与口型演出，严禁在画面底部、顶部或任何区域出现硬字幕、白字黑边字幕、双语字幕、字幕条、屏幕花字或台词飘字。"
    )
    if note:
        directive += note
    ref_line = build_ref_line(p, refs, n_shots)

    style_line = s.get("video_style_brief") or (
        f"{s.get('ratio', '16:9')}，{s.get('style', '').rstrip('。')}；"
        + ("中文普通话，语速自然，无字幕无报幕。" if s.get("dialogue") else "无台词，纯动作与表情喜剧，无字幕无报幕。")
    )
    chars_line = build_characters_line(s)
    cast_names = "、".join([c["name"] for c in cast] + [g["name"] for g in groups]) or "无"
    scene_label = p.get("scene_label") or (scenes[0]["name"] if scenes else "")
    space_rule = p.get("space_rule") or e.get("space_rule") or (scenes[0]["look"] if scenes else "")
    prop_cont = p.get("prop_continuity") or e.get("prop_continuity") or "；".join(p.get("continuity") or e.get("continuity") or [])
    state_label = p.get("state_label") or e.get("state_label") or "角色状态"
    state_rule = p.get("state_rule") or e.get("state_rule") or "外形与配饰方向严格沿用设定图，承接上一镜人物与道具状态，不复制、不瞬移。"
    prev_handoff = p.get("prev_handoff") or ("全片开场，按镜头1自然进入剧情。" if seg_index == 1 else "自然承接上一段结尾的人物站位、道具状态与情绪。")

    lines = [
        header,
        directive,
        ref_line,
        "",
        f"风格：{ensure_period(style_line)}",
        f"人物：{chars_line}",
        f"本段只出场：{cast_names}",
        f"场景：{scene_label}",
        f"空间：{ensure_period(space_rule)}",
        f"道具连续：{ensure_period(prop_cont)}",
    ]
    if state_rule:
        lines.append(f"{state_label}：{ensure_period(state_rule)}")
    scale_rule = (p.get("scale_rule") or e.get("scale_rule") or s.get("scale_rule") or "").strip()
    if scale_rule:
        lines.append(f"比例与景别：{ensure_period(scale_rule)}")
    lines.append(f"上一段交接：{ensure_period(prev_handoff)}")
    lines.append("")

    t = 0.0
    default_light = p.get("lighting") or f"{p.get('time', e.get('time', '白天'))}温暖明亮的自然日光，画面层次清晰、色彩轻快和谐。"
    for i, sh in enumerate(shots, 1):
        no = sh.get("_no", i)
        sh_dur = float(sh["dur"])
        lines.append(f"镜头{no}｜本段{fmt(t)}—{fmt(t + sh_dur)}秒")
        lines.append(f"画面：{ensure_period(sh['desc'])}")
        lines.append(f"灯光／氛围：{ensure_period(sh.get('lighting') or default_light)}")
        lines.append("")
        t += sh_dur

    dlgs = parse_dialogue_lines(p, shots)
    lines.append("台词（依剧情顺序，各说一次，仅通过角色语音与正确嘴型演出，严禁画面底部或任何区域出现硬字幕，可跨相邻镜头说完）：")
    if dlgs:
        lines.extend(dlgs)
    else:
        lines.append("无台词，纯动作与表情表演。")

    sfx_summary = p.get("sfx_summary") or "、".join(
        sh.get("sfx", "").strip("。；") for sh in shots if sh.get("sfx")
    )
    end_state = p.get("end_state") or "本段结尾动作与道具位置清晰稳定，自然收束或衔接下一段。"
    base_forbid = (e.get("forbidden") or "硬字幕、底端字幕、白字黑边对白字幕、双语字幕、字幕条、屏幕花字、台词飘字、报幕字卡、标题、乱码、文字标签、水印、保留黑白素描或宫格边框、人物复制、固定家具左右镜像、暗黑恐怖元素").strip("。")
    part_forbid = (p.get("part_forbidden") or "").strip("。")
    universal_forbid = "硬字幕、底端字幕、白字黑边对白字幕、双语字幕、字幕条、屏幕花字、台词飘字、报幕字卡、水印、AI生成字样、平台或工具标识、品牌Logo、签名、非要求角标、二维码"
    forbid = ensure_period("、".join(x for x in (base_forbid, part_forbid, universal_forbid) if x))

    lines.append(f"背景音效：{ensure_period(sfx_summary)}")
    lines.append(f"结束状态：{ensure_period(end_state)}")
    lines.append(f"禁止项：{forbid}")
    return "\n".join(lines)


def find_part(parts, arg_name):
    up = arg_name.upper()
    for k, p in enumerate(parts):
        if part_tag(k, p).upper() == up:
            return k, p
    if len(up) == 1 and "A" <= up <= "Z":
        idx = ord(up) - ord("A")
        if 0 <= idx < len(parts):
            return idx, parts[idx]
    if up.isdigit():
        idx = int(up) - 1
        if 0 <= idx < len(parts):
            return idx, parts[idx]
    sys.exit(f"找不到段落 {arg_name}")


def episode(series_dir, s, ep, args, *, write_output=write):
    ep_dir = os.path.join(series_dir, ep)
    e = load(os.path.join(ep_dir, "episode.json"))
    check_parts(e)
    parts = e["parts"]
    multi = len(parts) > 1
    ep_name = os.path.basename(os.path.normpath(ep_dir))
    out = os.path.join(ep_dir, "prompts")

    part_arg = part_tag(0, parts[0])
    if "--part" in args:
        part_arg = args[args.index("--part") + 1]

    if args and args[0] == "panel":
        k_shot = int(args[1])
        k_idx, p = find_part(parts, part_arg)
        tag = part_tag(k_idx, p)
        refs, _, _, _ = refs_for(series_dir, s, e, p, tag, multi, ep_name)
        sh = p["shots"][k_shot - 1]
        who = "，".join(f"图 {r['n']} 是{r['name']}" for r in refs if r["kind"] in ("char", "group"))
        n = len(p["shots"])
        body = (
            f"生成一格 {s.get('ratio', '16:9')} 动画分镜纯黑白铅笔素描草图（{grid_name(n)}单格）。"
            f"要求：纯黑白灰阶铅笔线稿、画面干净无彩色、绝无文字水印，仅左上角标纯数字序号 {k_shot}。"
            + (f"角色外形参考：{who}。" if who else "")
            + f"\n\n镜头 {k_shot}：{ensure_period(sh.get('sketch') or sh['desc'])}\n\n{IMAGE_CLEAN}"
        )
        write_output(
            os.path.join(out, f"故事板单格_{tag}_镜头{k_shot}.txt"),
            f"【单格故事板重出｜{tag} 第 {k_shot} 格】\n{CUT}\n\n{body}",
        )
        return

    if args and args[0] == "patch":
        a, b = (int(x) for x in args[1].split("-"))
        k_idx, p = find_part(parts, part_arg)
        tag = part_tag(k_idx, p)
        refs, cast, groups, scenes = refs_for(series_dir, s, e, p, tag, multi, ep_name)
        shots = p["shots"]
        default_per = e["duration"] / len(parts)
        seg_start = sum(float(x.get("duration", default_per)) for x in parts[:k_idx])
        start = sum(float(x["dur"]) for x in shots[:a - 1])
        sel = []
        for i in range(a, b + 1):
            sh = dict(shots[i - 1])
            sh["_no"] = i
            sel.append(sh)
        dur = sum(float(x["dur"]) for x in sel)
        if dur < 4:
            print("提醒：补拍不到 4 秒，即梦最短一般 4 秒，可多带相邻一格后再剪掉")
        note = f"本次仅补拍故事板第{a}—{b}格，开头和结尾均为干净硬切。"
        text = video_prompt(s, e, p, sel, refs, cast, groups, scenes, k_idx + 1, seg_start + start, dur, note)
        write_output(os.path.join(out, f"补拍_{tag}_{a}-{b}.txt"), text)
        print(
            f"替换区间：{tag} 的 {fmt(start)}–{fmt(start + dur)} 秒。"
            f"可用 `python compile.py replace 成片.mp4 {fmt(start)} {fmt(start + dur)} 补拍.mp4 新成片.mp4` 替换。"
        )
        return

    default_per = e["duration"] / len(parts)
    summary_rows = []
    all_video_blocks = []
    cursor = 0.0
    for k, p in enumerate(parts):
        tag = part_tag(k, p)
        per = float(p.get("duration", default_per))
        refs, cast, groups, scenes = refs_for(series_dir, s, e, p, tag, multi, ep_name)
        sb = storyboard_prompt(s, e, p, refs, groups, scenes, ep_name, tag, multi)
        vp = video_prompt(s, e, p, p["shots"], refs, cast, groups, scenes, k + 1, cursor, per)
        suffix = f"_{tag}" if multi else ""
        write_output(os.path.join(out, f"1_故事板{suffix}.txt"), sb)
        write_output(os.path.join(out, f"2_视频{suffix}.txt"), vp)
        all_video_blocks.append(vp)

        rows, cols = grid_of(len(p["shots"]))
        ref_str = "、".join(f"@图{r['n']} {r['name']}({os.path.basename(r['file'])})" for r in refs)
        span_str = f"{mmss(cursor)}—{mmss(cursor + per)}"
        print(f"[{tag}] {p.get('title') or e['title']}（{span_str}）：{len(p['shots'])} 格({rows}×{cols})｜{fmt(per)}s｜参考图 {len(refs)} 张")
        summary_rows.append((tag, p.get("title") or e["title"], span_str, f"{len(p['shots'])}格({rows}×{cols})", f"{fmt(per)}s", ref_str))
        cursor += per

    if multi:
        bundle_head = [
            f"# {ep.upper()}《{e['title']}》全{len(parts)}段即梦 Seedance 视频提示词合集",
            "",
            "> **格式规范**：已全量对齐高连续性单段提示词标准；每段亦可从对应独立文件 `prompts/2_视频_SXX.txt` 全选直接复制。",
            "",
            "---",
            "",
        ]
        write_output(os.path.join(out, f"00_{ep.upper()}全{len(parts)}段即梦视频提示词合集.md"), "\n".join(bundle_head) + "\n\n---\n\n".join(all_video_blocks))

    idx_lines = [
        f"# {ep.upper()}《{e['title']}》即梦画布全段制作总控索引",
        "",
        f"- **总时长**：{fmt(e['duration'])} 秒（共 {len(parts)} 段，全片 `00:00—{mmss(e['duration'])}`）",
        f"- **比例与模型**：`{s.get('ratio', '16:9')}`｜即梦画布 `Seedance 2.0 / 2.5 全能参考`｜先出 `480p` 核验，全部满意后再超清",
        "",
        "| 段号 | 剧情标题 | 全片时间段 | 故事板宫格 | 时长 | 按顺序框选参考图（严格对应 @图 编号） | 视频提示词文件 |",
        "|---|---|---|---|---|---|---|",
    ]
    for tag, title, span_str, gstr, dstr, rstr in summary_rows:
        vfile = f"prompts/2_视频_{tag}.txt" if multi else "prompts/2_视频.txt"
        idx_lines.append(f"| {tag} | {title} | {span_str} | {gstr} | {dstr} | {rstr} | `{vfile}` |")
    write_output(os.path.join(ep_dir, "即梦画布制作总控索引.md"), "\n".join(idx_lines))


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    series_dir, what = sys.argv[1], sys.argv[2]
    s = load(os.path.join(series_dir, "series.json"))
    if what == "sheets":
        sheets(series_dir, s)
    else:
        episode(series_dir, s, what, sys.argv[3:])


if __name__ == "__main__":
    main()
