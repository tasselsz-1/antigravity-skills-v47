"""动漫 S3 产物（episode.json / 2_视频_SXX.txt / refs/）→ Google Flow Omni 1.2 Flash 解耦适配器。

职责边界：
1. 纯确定性只读解析动漫 S3 工程（同时兼容新版 Seedance 2.5 18槽位与旧版 EP01 格式），绝不修改原始 S3 文件；
2. 过滤黑白四宫格故事板并约束 <= 6 张纯彩图槽位，自动标出格式卡 V1.2 风险（同机位歧义 / 亚空间紧跟特写 / 强连贯保护）；
3. 输出 `flow_runner.py` 可直接消费的隔离工作区（cuts.csv + 第三棒_视频推流投喂总表.json + flow_video_job.json），
   彻底解耦 Flow 执行器与 video-recreation 主链，不直接发起任何付费云端调用。
"""
from __future__ import annotations

import csv
import json
import math
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .constants import (
    AMBIGUOUS_CONTINUITY_MARKERS,
    FORMAT_CARD_VERSION,
    HARD_CUT_MARKERS,
    MAX_PURE_COLOR_REFS,
    OMNI_DISCOUNT_MAX_SEC,
    STRONG_CONTINUITY_MARKERS,
    SUBSPACE_TRACKING_MARKERS,
    estimate_omni_credits,
    is_grayscale_storyboard_path,
    validate_video_profile,
)

_HEADER_RE = re.compile(r"【第(\d+)段｜([^｜】]+)(?:｜[^｜】]*?(\d+)\s*秒)?")
_REF_PATH_RE = re.compile(
    r"(?:refs|ep\d+/storyboards)/[^\s，。；、）)「」\"']+\.(?:png|jpg|jpeg|webp)",
    re.IGNORECASE,
)
_SHOT_HEADER_RE = re.compile(
    r"^镜头\s*(\d+)\s*[｜|]\s*(?:本段\s*)?(\d+(?:\.\d+)?)\s*[—\-–~至]\s*(\d+(?:\.\d+)?)\s*秒",
)
_DIALOGUE_LINE_RE = re.compile(r"(?:[\d\.—\-秒\s]+)?([^：:\n]{1,12})[：:]\s*[“\"]([^”\"]+)[”\"]")


@dataclass
class ShotSpec:
    index: int
    start_sec: float
    end_sec: float
    duration_sec: float
    camera: str = ""
    lighting: str = ""
    visual: str = ""
    dialogue: str = ""
    sfx: str = ""
    forbid: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class JimengSegmentSpec:
    segment_id: str
    title: str
    duration_sec: float
    format_kind: str  # seedance25 | legacy
    source_prompt_path: str
    storyboard_path: str | None = None
    color_refs: list[str] = field(default_factory=list)
    extra_ref_hints: list[str] = field(default_factory=list)
    scene_line: str = ""
    space_rule: str = ""
    prop_continuity: str = ""
    end_state: str = ""
    global_forbidden: str = ""
    shots: list[ShotSpec] = field(default_factory=list)
    dialogues: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SplitPartSpec:
    part_index: int
    runner_segment_id: str
    source_segment_id: str
    shot_indices: list[int]
    start_sec: float
    end_sec: float
    gen_duration_sec: int
    cut_in_type: str  # OPENING | PHYSICAL_HARD_CUT
    credits_720p: float
    credits_with_1080p: float
    zero_credit_1080p: bool
    dialogues: list[str] = field(default_factory=list)
    guard_notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SplitPlan:
    source_segment_id: str
    split_after_shot: int  # 0 = unbroken, 2 = Shot2->3, 3 = Shot3->4
    rationale: str
    parts: list[SplitPartSpec]
    total_credits_720p: float
    total_credits_with_1080p: float
    baseline_15s_credits_with_1080p: float
    saved_credits_with_1080p: float
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AnimeEpisodeBundle:
    series_root: str
    episode_dir: str
    episode_id: str
    title: str
    aspect_ratio: str
    segments: list[JimengSegmentSpec]

    def get_segment(self, seg_id: str) -> JimengSegmentSpec:
        norm = _normalize_anime_seg_id(seg_id)
        for s in self.segments:
            if s.segment_id == norm:
                return s
        raise KeyError(f"在 {self.episode_dir} 未找到段落 {seg_id}（标准化为 {norm}）")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _normalize_anime_seg_id(raw: str) -> str:
    m = re.search(r"(\d+)", str(raw or ""))
    if not m:
        raise ValueError(f"无法解析段落编号: {raw}")
    return f"S{int(m.group(1)):02d}"


def _dedup_keep_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        key = item.strip().replace("\\", "/")
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _resolve_ref_file(ref_rel: str, series_root: Path, episode_dir: Path) -> Path:
    norm = ref_rel.strip().replace("\\", "/")
    p = Path(norm)
    if p.is_absolute():
        return p
    for base in (series_root, episode_dir, episode_dir.parent):
        cand = base / norm
        if cand.is_file():
            return cand.resolve()
    return (series_root / norm).resolve()


def parse_jimeng_prompt_file(prompt_path: Path | str, *, series_root: Path | None = None) -> JimengSegmentSpec:
    """解析单段即梦提示词（同时兼容新版 Seedance 2.5 18槽位与旧版 EP01 格式）。"""
    fp = Path(prompt_path).resolve()
    text = fp.read_text(encoding="utf-8")
    lines = [ln.rstrip("\r") for ln in text.splitlines()]

    seg_m = re.search(r"S(\d+)", fp.stem, re.IGNORECASE)
    seg_id = f"S{int(seg_m.group(1)):02d}" if seg_m else "S01"
    title = seg_id
    dur_sec = 15.0
    if lines:
        hm = _HEADER_RE.search(lines[0])
        if hm:
            seg_id = f"S{int(hm.group(1)):02d}"
            title = hm.group(2).strip()
            if hm.group(3):
                dur_sec = float(hm.group(3))

    format_kind = "seedance25" if "{{Mixed" in text else "legacy"

    # 解析参考图路径，严格剥离纯灰四宫格故事板
    raw_refs: list[str] = []
    extra_hints: list[str] = []
    for ln in lines[:20]:
        if "@图" in ln or "{{Mixed" in ln or "refs/" in ln:
            found = _REF_PATH_RE.findall(ln)
            for ref in found:
                if "_wide_small/" in ref.replace("\\", "/"):
                    extra_hints.append(ref)
                else:
                    raw_refs.append(ref)

    storyboard_path: str | None = None
    color_refs: list[str] = []
    for ref in _dedup_keep_order(raw_refs):
        if is_grayscale_storyboard_path(ref):
            storyboard_path = ref
        else:
            color_refs.append(ref)

    # 提取关键全局字段
    scene_line = ""
    space_rule = ""
    prop_continuity = ""
    end_state = ""
    global_forbidden = ""
    for ln in lines:
        s = ln.strip()
        if s.startswith("场景："):
            scene_line = s[3:].strip()
        elif s.startswith("空间关系：") or s.startswith("空间："):
            space_rule = s.split("：", 1)[1].strip()
        elif s.startswith("道具与动作：") or s.startswith("道具连续：") or s.startswith("核心道具锁定："):
            prop_continuity = (prop_continuity + " " + s.split("：", 1)[1].strip()).strip()
        elif s.startswith("结束状态："):
            end_state = s.split("：", 1)[1].strip()
        elif s.startswith("全段禁止项：") or s.startswith("禁止项："):
            if not global_forbidden or s.startswith("全段禁止项："):
                global_forbidden = s.split("：", 1)[1].strip()

    # 解析分镜块 镜头1..N
    shots: list[ShotSpec] = []
    cur: ShotSpec | None = None
    in_tail_dialogue_block = False
    tail_dialogues: list[str] = []

    for ln in lines:
        s = ln.strip()
        sm = _SHOT_HEADER_RE.match(s)
        if sm:
            if cur is not None:
                shots.append(cur)
            st, ed = float(sm.group(2)), float(sm.group(3))
            cur = ShotSpec(
                index=int(sm.group(1)),
                start_sec=st,
                end_sec=ed,
                duration_sec=round(max(0.0, ed - st), 2),
            )
            in_tail_dialogue_block = False
            continue
        if s.startswith("台词（"):
            if cur is not None:
                shots.append(cur)
                cur = None
            in_tail_dialogue_block = True
            continue
        if s.startswith(("结束状态：", "全段禁止项：", "背景音效：")) and cur is None:
            in_tail_dialogue_block = False
            continue
        if in_tail_dialogue_block and s:
            if _DIALOGUE_LINE_RE.search(s):
                tail_dialogues.append(s)
            continue
        if cur is not None and s:
            if s.startswith("镜头："):
                cur.camera = s[3:].strip()
            elif s.startswith(("灯光 氛围：", "灯光／氛围：", "灯光/氛围：")):
                cur.lighting = s.split("：", 1)[1].strip()
            elif s.startswith("画面："):
                cur.visual = s[3:].strip()
            elif s.startswith("台词："):
                val = s[3:].strip()
                cur.dialogue = "" if val in ("无", "无。") else val
            elif s.startswith("背景音效："):
                cur.sfx = s[5:].strip()
            elif s.startswith("禁止项："):
                cur.forbid = s[4:].strip()
    if cur is not None:
        shots.append(cur)

    # 汇总对白
    dialogues = [sh.dialogue for sh in shots if sh.dialogue]
    if not dialogues and tail_dialogues:
        dialogues = tail_dialogues

    # 静态体检警告（映射格式卡 V1.2 红线）
    warnings: list[str] = []
    if len(color_refs) > MAX_PURE_COLOR_REFS:
        warnings.append(
            f"OVER_6_COLOR_REFS: 原提示词含 {len(color_refs)} 张彩图，超过双端上限 {MAX_PURE_COLOR_REFS} 张（须合并/裁剪为 <= {MAX_PURE_COLOR_REFS} 张）"
        )
    if storyboard_path:
        warnings.append(
            f"STORYBOARD_STRIPPED: 已按规则 2 自动剔除黑白故事板 {storyboard_path}（仅作构图蓝图，绝不传入 Omni）"
        )
    for sh in shots:
        joined = f"{sh.camera} {sh.visual}"
        for kw in AMBIGUOUS_CONTINUITY_MARKERS:
            if kw in joined.lower() or kw in joined:
                warnings.append(
                    f"AMBIGUOUS_SAME_CAMERA(镜头{sh.index}): 含 '{kw}'，按规则 4 须明确三分 [HARD_CUT]/[SAME_AXIS_CUT]/[CONTINUOUS_LOCK]"
                )
                break
        for kw in SUBSPACE_TRACKING_MARKERS:
            if kw in joined.lower() or kw in joined:
                warnings.append(
                    f"SUBSPACE_TRACKING_RISK(镜头{sh.index}): 含 '{kw}'，按规则 10 须改为低机位双地标同时入画防“亚空间”"
                )
                break

    if series_root is not None:
        color_refs = [str(_resolve_ref_file(r, series_root, fp.parent.parent)) for r in color_refs]
        extra_hints = [str(_resolve_ref_file(r, series_root, fp.parent.parent)) for r in _dedup_keep_order(extra_hints)]

    return JimengSegmentSpec(
        segment_id=seg_id,
        title=title,
        duration_sec=dur_sec,
        format_kind=format_kind,
        source_prompt_path=str(fp),
        storyboard_path=storyboard_path,
        color_refs=color_refs,
        extra_ref_hints=_dedup_keep_order(extra_hints),
        scene_line=scene_line,
        space_rule=space_rule,
        prop_continuity=prop_continuity,
        end_state=end_state,
        global_forbidden=global_forbidden,
        shots=shots,
        dialogues=dialogues,
        warnings=warnings,
    )


def load_anime_episode(episode_dir: Path | str, *, series_root: Path | None = None) -> AnimeEpisodeBundle:
    """只读加载动漫 S3 单集资产（series.json + episode.json + prompts/2_视频_SXX.txt）。"""
    ep_dir = Path(episode_dir).resolve()
    s_root = Path(series_root).resolve() if series_root else ep_dir.parent
    ep_json_fp = ep_dir / "episode.json"
    series_json_fp = s_root / "series.json"

    ep_meta = json.loads(ep_json_fp.read_text(encoding="utf-8")) if ep_json_fp.is_file() else {}
    series_meta = json.loads(series_json_fp.read_text(encoding="utf-8")) if series_json_fp.is_file() else {}

    prompts_dir = ep_dir / "prompts"
    prompt_files = sorted(prompts_dir.glob("2_视频_S*.txt")) if prompts_dir.is_dir() else []
    segments = [parse_jimeng_prompt_file(pf, series_root=s_root) for pf in prompt_files]

    return AnimeEpisodeBundle(
        series_root=str(s_root),
        episode_dir=str(ep_dir),
        episode_id=ep_dir.name,
        title=str(ep_meta.get("title") or ep_dir.name),
        aspect_ratio=str(series_meta.get("ratio") or "16:9"),
        segments=segments,
    )


def _has_strong_continuity(shot: ShotSpec) -> bool:
    blob = f"{shot.camera} {shot.visual}"
    return any(k in blob for k in STRONG_CONTINUITY_MARKERS) and not any(k in blob for k in ("反打", "硬切", "切至", "切入"))


def _has_hard_cut_signal(prev_shot: ShotSpec, next_shot: ShotSpec) -> bool:
    blob = f"{next_shot.camera} {next_shot.visual}"
    if any(k in blob for k in HARD_CUT_MARKERS):
        return True
    return bool(prev_shot.camera and next_shot.camera and prev_shot.camera != next_shot.camera)


def recommend_split_plan(
    seg: JimengSegmentSpec,
    *,
    split_after_shot: int | None = None,
    prefer_discount: bool = True,
) -> SplitPlan:
    """按格式卡 V1.2 规则 5 推荐物理硬切分段方案（<=10s 吃折扣 + 镜2->3 强连贯不强制切分）。"""
    shots = seg.shots
    baseline_15 = estimate_omni_credits(min(15.0, max(1.0, seg.duration_sec)), include_upscale_1080p=True)
    if not shots or seg.duration_sec <= OMNI_DISCOUNT_MAX_SEC or not prefer_discount:
        gen_sec = max(1, min(15, int(math.ceil(seg.duration_sec))))
        c720 = estimate_omni_credits(gen_sec, include_upscale_1080p=False)
        c1080 = estimate_omni_credits(gen_sec, include_upscale_1080p=True)
        part = SplitPartSpec(
            part_index=1,
            runner_segment_id=f"{seg.segment_id}_P1",
            source_segment_id=seg.segment_id,
            shot_indices=[s.index for s in shots],
            start_sec=0.0,
            end_sec=seg.duration_sec,
            gen_duration_sec=gen_sec,
            cut_in_type="OPENING",
            credits_720p=c720,
            credits_with_1080p=c1080,
            zero_credit_1080p=(gen_sec <= OMNI_DISCOUNT_MAX_SEC),
            dialogues=list(seg.dialogues),
        )
        return SplitPlan(
            source_segment_id=seg.segment_id,
            split_after_shot=0,
            rationale="本段时长 <=10s 或显式关闭拆段，单段直出。",
            parts=[part],
            total_credits_720p=c720,
            total_credits_with_1080p=c1080,
            baseline_15s_credits_with_1080p=baseline_15,
            saved_credits_with_1080p=round(baseline_15 - c1080, 2),
            warnings=list(seg.warnings),
        )

    # 判定切分位置（仅支持 0=不拆 / 2=镜2->3 / 3=镜3->4）
    chosen = split_after_shot
    rationale = ""
    if chosen is None:
        if len(shots) >= 4:
            sh2, sh3, sh4 = shots[1], shots[2], shots[3]
            strong_2_3 = _has_strong_continuity(sh3)
            hard_2_3 = _has_hard_cut_signal(sh2, sh3)
            hard_3_4 = _has_hard_cut_signal(sh3, sh4)
            # 1) 镜2->3 若强连贯，严禁强拆 2->3，优先挪刀镜3->4
            if strong_2_3:
                if sh3.end_sec <= 11.0 and hard_3_4:
                    chosen = 3
                    rationale = "镜2→镜3 存在强连贯保护（规则5豁免），改在镜3→镜4 物理硬切。"
                else:
                    chosen = 0
                    rationale = "镜2→镜3 及全段强连贯保护，不强行拆段。"
            elif hard_2_3 and sh2.end_sec <= OMNI_DISCOUNT_MAX_SEC and (seg.duration_sec - sh2.end_sec) <= OMNI_DISCOUNT_MAX_SEC:
                chosen = 2
                rationale = f"镜2→镜3 为清晰硬切边界，按 {int(round(sh2.end_sec))}s + {int(round(seg.duration_sec - sh2.end_sec))}s 双段 <=10s 吃满 0 积分 1080p 折扣。"
            elif hard_3_4 and sh3.end_sec <= 11.0:
                chosen = 3
                rationale = "镜3→镜4 为主硬切边界，按 10s + 5s（压紧至 <=10s）物理硬切吃满折扣。"
            else:
                chosen = 3
                rationale = "默认落刀镜3→镜4（10s + 5s）以避免切断镜2→镜3 动作连贯性。"
        else:
            chosen = 0
            rationale = "镜头数不足 4 镜，保持整段生成。"
    else:
        rationale = f"按用户显式指定 split_after_shot={chosen} 执行分段。"

    if chosen == 0 or chosen >= len(shots):
        return recommend_split_plan(seg, split_after_shot=0, prefer_discount=False)

    left_shots = shots[:chosen]
    right_shots = shots[chosen:]
    raw_cut = left_shots[-1].end_sec
    # 若镜3->4 原切点为 11s（如 4+3.5+3.5=11s），按实测 V1.2 压缩至 10s+5s 以吃满 <=10s 折扣（除非超出 11.5s）
    if chosen == 3 and 10.0 < raw_cut <= 11.5 and seg.duration_sec == 15.0:
        part_a_dur, part_b_dur = 10, 5
        cut_sec = 10.0
    else:
        part_a_dur = max(1, min(15, int(round(raw_cut))))
        part_b_dur = max(1, min(15, int(round(seg.duration_sec - raw_cut))))
        cut_sec = float(part_a_dur)

    part_a_guards: list[str] = []
    part_b_guards: list[str] = [
        "规则4: 段首必须显式声明 INSTANT HARD CUT（禁止 camera pull-back / zoom-out）",
        "规则8: 若下段仅出现道具局部/结果态，须用 Part A 实拍尾帧替换完整白底道具图，并锁第 1 帧广角机位",
        "规则9: 含固定随身道具+手势时，显式锁定左右手互斥分工",
    ]
    for sh in left_shots:
        if any(k in f"{sh.camera} {sh.visual}" for k in SUBSPACE_TRACKING_MARKERS):
            part_a_guards.append(f"规则10(镜头{sh.index}): 改为固定低机位双地标同时入画，杜绝紧跟空地“亚空间”")

    parts = [
        SplitPartSpec(
            part_index=1,
            runner_segment_id=f"{seg.segment_id}_PartA",
            source_segment_id=seg.segment_id,
            shot_indices=[s.index for s in left_shots],
            start_sec=0.0,
            end_sec=cut_sec,
            gen_duration_sec=part_a_dur,
            cut_in_type="OPENING",
            credits_720p=estimate_omni_credits(part_a_dur, include_upscale_1080p=False),
            credits_with_1080p=estimate_omni_credits(part_a_dur, include_upscale_1080p=True),
            zero_credit_1080p=(part_a_dur <= OMNI_DISCOUNT_MAX_SEC),
            dialogues=[s.dialogue for s in left_shots if s.dialogue],
            guard_notes=part_a_guards,
        ),
        SplitPartSpec(
            part_index=2,
            runner_segment_id=f"{seg.segment_id}_PartB",
            source_segment_id=seg.segment_id,
            shot_indices=[s.index for s in right_shots],
            start_sec=cut_sec,
            end_sec=round(cut_sec + part_b_dur, 2),
            gen_duration_sec=part_b_dur,
            cut_in_type="PHYSICAL_HARD_CUT",
            credits_720p=estimate_omni_credits(part_b_dur, include_upscale_1080p=False),
            credits_with_1080p=estimate_omni_credits(part_b_dur, include_upscale_1080p=True),
            zero_credit_1080p=(part_b_dur <= OMNI_DISCOUNT_MAX_SEC),
            dialogues=[s.dialogue for s in right_shots if s.dialogue],
            guard_notes=part_b_guards,
        ),
    ]
    tot720 = round(sum(p.credits_720p for p in parts), 2)
    tot1080 = round(sum(p.credits_with_1080p for p in parts), 2)
    return SplitPlan(
        source_segment_id=seg.segment_id,
        split_after_shot=chosen,
        rationale=rationale,
        parts=parts,
        total_credits_720p=tot720,
        total_credits_with_1080p=tot1080,
        baseline_15s_credits_with_1080p=baseline_15,
        saved_credits_with_1080p=round(baseline_15 - tot1080, 2),
        warnings=list(seg.warnings),
    )


def render_omni_prompt_skeleton(
    seg: JimengSegmentSpec,
    part: SplitPartSpec,
    *,
    images: list[str],
    aspect_ratio: str = "16:9",
) -> str:
    """按格式卡 V1.2 生成四段式 Omni 1.2 Flash 提示词骨架（供精修后直投 flow_runner）。"""
    shot_map = {s.index: s for s in seg.shots}
    lines: list[str] = [
        f"Vibrant, heartwarming 3D CGI children's educational animation (Pixar-inspired soft global illumination, {aspect_ratio} widescreen, {part.gen_duration_sec} seconds).",
        "",
        "Asset Reference Binding (CRITICAL):",
    ]
    for idx, img in enumerate(images, 1):
        lines.append(f"- Image {idx}: {Path(img).name} (strict visual reference).")
    lines.append(
        "- CRITICAL FIRST-FRAME LOCK: Never render any reference image's white/studio backdrop or character turnaround sheet on frame 1; open directly inside the full colorful 3D scene."
    )
    if part.cut_in_type == "PHYSICAL_HARD_CUT":
        lines.append(
            "- CRITICAL PHYSICAL HARD-CUT LOCK: Start directly on this shot's locked framing from frame 1 (strictly NO camera pull-back, NO zoom-out, NO continuous transition from upstream segment)."
        )
    lines.append("")
    lines.append("Shot Breakdown (strict timecodes):")
    acc = 0.0
    for pos, s_idx in enumerate(part.shot_indices):
        sh = shot_map.get(s_idx)
        if not sh:
            continue
        rem = max(1.0, round(part.gen_duration_sec - acc, 2))
        dur = min(sh.duration_sec, rem) if pos < len(part.shot_indices) - 1 else rem
        ed = round(acc + dur, 2)
        prefix = "" if pos == 0 else "INSTANT HARD CUT to "
        lines.append(f"[{acc:.1f}s-{ed:.1f}s] {prefix}Shot {sh.index} ({sh.camera or 'framing'}): {sh.visual}")
        if sh.dialogue:
            lines.append(f"  Dialogue (Mandarin Chinese, spoken once clearly): {sh.dialogue}")
        else:
            lines.append("  No dialogue, lips naturally closed.")
        if sh.sfx:
            lines.append(f"  SFX: {sh.sfx}")
        acc = ed

    lines.extend([
        "",
        "Global Audio & Cleanliness Rules:",
        "- Standard Mandarin Chinese spoken clearly at a child-friendly pace, each line spoken ONCE with breathing headroom; strictly NO background music bed.",
        "- Strictly ZERO on-screen subtitles, captions, text labels, watermarks, split-screen borders, or grayscale storyboard panels.",
    ])
    if part.guard_notes:
        lines.append("# Format Card V1.2 Pre-Flight Guard Notes:")
        for note in part.guard_notes:
            lines.append(f"# - {note}")
    return "\n".join(lines).strip() + "\n"


def _validate_pure_color_images(images: list[str]) -> list[str]:
    clean = [str(x).strip() for x in images if str(x).strip()]
    if len(clean) > MAX_PURE_COLOR_REFS:
        raise ValueError(
            f"Omni 参考图数量 {len(clean)} 超过双端硬上限 {MAX_PURE_COLOR_REFS} 张（格式卡 V1.2 规则 2）"
        )
    for img in clean:
        if is_grayscale_storyboard_path(img):
            raise ValueError(f"严禁将黑白四宫格故事板传给 Omni：{img}（格式卡 V1.2 规则 2）")
    return clean


def stage_flow_runner_workspace(
    episode_dir: Path | str,
    *,
    output_workspace: Path | str,
    segment_ids: list[str] | None = None,
    split_overrides: dict[str, int] | None = None,
    prompt_files: dict[str, str | Path] | None = None,
    image_overrides: dict[str, list[str]] | None = None,
    flow_profile: str = "account_2",
    series_root: Path | None = None,
    episode_label: str | None = None,
) -> dict[str, Any]:
    """将动漫 S3 产物物化为 flow_runner.py 可直接消费的解耦工作区（0 积分、零改写源目录）。

    产物：
      - `<out_ws>/flow_video_job.json`（对齐 governance/contracts/flow-video.yaml）
      - `<out_ws>/中间文件/在制工作区/<ep_label>/cuts.csv`
      - `<out_ws>/中间文件/在制工作区/<ep_label>/第三棒_视频推流投喂总表.json`
      - `<out_ws>/prompts_staged/<runner_seg_id>.txt`
    """
    validate_video_profile(flow_profile)
    bundle = load_anime_episode(episode_dir, series_root=series_root)
    out_ws = Path(output_workspace).resolve()
    ep_num_m = re.search(r"(\d+)", bundle.episode_id)
    ep_lbl = episode_label or (f"第{int(ep_num_m.group(1)):02d}集" if ep_num_m else bundle.episode_id)

    work_ep_dir = out_ws / "中间文件" / "在制工作区" / ep_lbl
    raw_vid_dir = work_ep_dir / "原始生成视频"
    staged_prompts_dir = out_ws / "prompts_staged"
    for d in (work_ep_dir, raw_vid_dir, staged_prompts_dir):
        d.mkdir(parents=True, exist_ok=True)

    target_segs = (
        [bundle.get_segment(sid) for sid in segment_ids]
        if segment_ids
        else list(bundle.segments)
    )
    overrides = {_normalize_anime_seg_id(k): int(v) for k, v in (split_overrides or {}).items()}
    prompt_map = prompt_files or {}
    img_map = image_overrides or {}

    cuts_rows: list[dict[str, Any]] = []
    manifest_segments: list[dict[str, Any]] = []
    job_parts: list[dict[str, Any]] = []
    runner_idx = 0
    total_credits = 0.0

    for seg in target_segs:
        plan = recommend_split_plan(seg, split_after_shot=overrides.get(seg.segment_id))
        for part in plan.parts:
            runner_idx += 1
            runner_seg_id = f"segment_{runner_idx:02d}"
            imgs = img_map.get(part.runner_segment_id) or img_map.get(runner_seg_id) or list(seg.color_refs[:MAX_PURE_COLOR_REFS])
            imgs = _validate_pure_color_images(imgs)

            ext_prompt_path = prompt_map.get(part.runner_segment_id) or prompt_map.get(runner_seg_id)
            if ext_prompt_path:
                prompt_text = Path(ext_prompt_path).read_text(encoding="utf-8").strip() + "\n"
                prompt_source = str(Path(ext_prompt_path).resolve())
            else:
                prompt_text = render_omni_prompt_skeleton(seg, part, images=imgs, aspect_ratio=bundle.aspect_ratio)
                prompt_source = "skeleton_v1_2"

            staged_prompt_fp = staged_prompts_dir / f"{runner_seg_id}_{part.runner_segment_id}.txt"
            staged_prompt_fp.write_text(prompt_text, encoding="utf-8")

            video_assets = {
                "video_assets": {
                    "mode": "Ingredients",
                    "duration_sec": part.gen_duration_sec,
                    "handles_trim_at_sec": float(part.gen_duration_sec),
                    "images": imgs,
                    "end_frame": None,
                    "audio_refs": [],
                }
            }
            raw_body = (
                f"镜头{runner_idx:02d}：正片 {part.start_sec:.3f}–{part.end_sec:.3f} s，"
                f"生成 {part.gen_duration_sec} s，段内裁切点 {float(part.gen_duration_sec):.3f} s。\n\n"
                f"```json\n{json.dumps(video_assets, ensure_ascii=False, indent=2)}\n```\n\n"
                f"### Flow 英文提示词\n\n```text\n{prompt_text.strip()}\n```\n"
            )
            total_credits += part.credits_720p

            cuts_rows.append({
                "segment": runner_seg_id,
                "shot": f"镜头{runner_idx:02d}",
                "start_sec": f"{part.start_sec:.3f}",
                "end_sec": f"{part.end_sec:.3f}",
                "duration_sec": f"{float(part.gen_duration_sec):.3f}",
                "gen_duration_sec": part.gen_duration_sec,
                "model_route": "Omni Flash 1.2",
                "video_mode": "Ingredients",
                "need_tail_frame": "False",
                "is_golden_15s": "False",
                "is_climax": "False",
                "scene": seg.scene_line or seg.title,
                "summary": f"{bundle.episode_id.upper()}_{part.runner_segment_id} {part.gen_duration_sec}s ({part.cut_in_type})",
                "intent_lock": f"{part.source_segment_id} shots={part.shot_indices}",
                "is_last_shot_in_segment": "1",
            })

            manifest_segments.append({
                "segment": runner_seg_id,
                "header": f"{seg.scene_line or seg.title} {part.runner_segment_id} {part.gen_duration_sec}s｜Omni Flash 1.2",
                "episode_time_range": f"{part.start_sec:.3f}s-{part.end_sec:.3f}s",
                "duration_sec": float(part.gen_duration_sec),
                "veo_tier_sec": part.gen_duration_sec,
                "handles_trim_sec": 0.0,
                "scheme_a_cross_scene_merge_forbidden": True,
                "shot_count": len(part.shot_indices),
                "input_paradigm": f"Omni Flash 1.2 | Ingredients | {part.gen_duration_sec}s",
                "is_golden_15s": False,
                "engine_channel": "Omni Flash 1.2",
                "batch_size": "x1",
                "upscale_mode": "720p 原生，≤10s 可0积分升1080p" if part.zero_credit_1080p else "720p 原生（>10s 超分+1分/秒）",
                "estimated_flow_credits": part.credits_720p,
                "dialogues": part.dialogues,
                "raw_body": raw_body,
                "segment_dialogue_wavs": [],
                "matched_character_refs": [],
                "all_segment_frames": [],
                "multimodal_ingredients_list": imgs,
                "first_frame_path": "",
                "second_frame_path": "",
                "last_frame_path": "EXEMPTED_NO_TAIL_FRAME_NEEDED",
                "gen_duration_sec": float(part.gen_duration_sec),
                "model_route": "Omni Flash 1.2",
                "video_mode": "Ingredients",
                "need_tail_frame": False,
            })

            job_parts.append({
                "runner_segment_id": runner_seg_id,
                "logical_part_id": part.runner_segment_id,
                "source_segment_id": part.source_segment_id,
                "shot_indices": part.shot_indices,
                "gen_duration_sec": part.gen_duration_sec,
                "cut_in_type": part.cut_in_type,
                "zero_credit_1080p": part.zero_credit_1080p,
                "credits_720p": part.credits_720p,
                "images": imgs,
                "staged_prompt_path": str(staged_prompt_fp),
                "prompt_source": prompt_source,
                "guard_notes": part.guard_notes,
            })

    cuts_fp = work_ep_dir / "cuts.csv"
    fieldnames = [
        "segment", "shot", "start_sec", "end_sec", "duration_sec", "gen_duration_sec",
        "model_route", "video_mode", "need_tail_frame", "is_golden_15s", "is_climax",
        "scene", "summary", "intent_lock", "is_last_shot_in_segment",
    ]
    with cuts_fp.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(cuts_rows)

    feeding_manifest = {
        "project_root": str(out_ws),
        "episode": ep_lbl,
        "aspect_ratio": bundle.aspect_ratio,
        "placeholders_check": {
            "has_unfilled_visual_style": False,
            "has_unfilled_cast": False,
            "ready_for_push": True,
        },
        "flow_character_cards": [],
        "dialogue_audio_dir": str(work_ep_dir),
        "delivery_05_track_dir": str(work_ep_dir),
        "dialogue_wavs_count": 0,
        "total_segments": len(manifest_segments),
        "estimated_total_flow_credits": round(total_credits, 2),
        "segments": manifest_segments,
        "flow_only": True,
        "audio_stage": "NATIVE_OMNI_DIALOGUE",
    }
    manifest_fp = work_ep_dir / "第三棒_视频推流投喂总表.json"
    manifest_fp.write_text(json.dumps(feeding_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    job_contract = {
        "schema": 1,
        "contract": "governance/contracts/flow-video.yaml",
        "source_mode": "anime_s3",
        "format_card_version": FORMAT_CARD_VERSION,
        "flow_profile": flow_profile,
        "series_root": bundle.series_root,
        "episode_dir": bundle.episode_dir,
        "episode_id": bundle.episode_id,
        "episode_label": ep_lbl,
        "aspect_ratio": bundle.aspect_ratio,
        "runner_workspace": str(out_ws),
        "cuts_csv": str(cuts_fp),
        "feeding_manifest": str(manifest_fp),
        "estimated_total_credits_720p": round(total_credits, 2),
        "parts": job_parts,
    }
    job_fp = out_ws / "flow_video_job.json"
    job_fp.write_text(json.dumps(job_contract, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return job_contract
