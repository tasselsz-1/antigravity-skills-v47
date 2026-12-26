"""Episode asset discovery, prompt markdown parsing, and Mixed slot planner."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
import re
from typing import Any

from .errors import EpisodeParseError

IMAGE_EXTS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp"})
AUDIO_EXTS: frozenset[str] = frozenset({".wav", ".mp3", ".m4a", ".flac", ".aac", ".ogg"})

GENERIC_FILENAME_TOKENS: frozenset[str] = frozenset({
    "男主", "女主", "身份", "实际图", "原生版", "原生", "全身", "单人",
    "正面", "侧面", "半身", "特写", "脸部", "锚点", "阶段", "标准", "参考",
    "声线", "声线参考",
})

CLOTHING_SYNONYMS: dict[str, tuple[str, ...]] = {
    "灰裙": ("灰裙", "灰百褶裙", "灰色百褶裙", "百褶裙"),
    "黑短裤": ("黑短裤", "黑色短裤"),
    "西装": ("西装", "单排扣西装", "炭灰西装", "炭灰单排扣西装"),
    "赤上身黑裤": ("赤上身黑裤", "赤上身", "赤裸上身", "赤膊"),
    "赤上身": ("赤上身", "赤裸上身", "赤膊"),
}

_SEG_HEADER_RE = re.compile(r"^##\s+(segment_\d+)\s*[｜|]\s*(.+)$")
_DURATION_RE = re.compile(r"(\d+)\s*[–\-~至到]\s*(\d+)\s*秒")
_PENDING_RE = re.compile(r"^>\s*待核[^：:]*[：:]\s*(.+)$")
_SHOT_HEADER_RE = re.compile(r"^镜头\s*(\d+)\s*[：:]\s*([^\s【]+)\s*【([^】]+)】")
_KEYFRAME_RE = re.compile(r"^镜头\s*(\d+)_([^.]+)$")
_CHAR_ID_FILE_RE = re.compile(r"^(C\d+[A-Z]*)_(.+)$")
_EP_ID_FILE_RE = re.compile(r"^(EP\d+_([^_]+))(?:_(.+))?$")
_VERSION_RE = re.compile(r"_v(\d+)(?=\.[^.]+$|$)", re.IGNORECASE)
_DIALOGUE_LINE_RE = re.compile(
    r"^(?:(\d+(?:\.\d+)?\s*[-–~]\s*\d+(?:\.\d+)?s?)\s*)?([^：:]+?)\s*[：:]\s*(.*)$"
)
_OFFSCREEN_CLAUSE_RE = re.compile(
    r"[^，。；;\n]*(?:均在画外|在画外|脸在画外|画外)[^，。；;\n]*"
)
_NEGATION_CLAUSE_RE = re.compile(
    r"(?:不切换|不穿|不虚构|不复制|不借用|禁止|非)[^，。；;\n]*"
)


@dataclass
class CharacterProfile:
    """Bidirectional character record linking ID, name/aliases, images, and voices."""

    char_id: str
    name: str
    aliases: list[str] = field(default_factory=list)
    image_paths: list[str] = field(default_factory=list)
    voice_paths: list[str] = field(default_factory=list)
    look_descriptions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DialogueLine:
    """Single parsed dialogue utterance within a shot."""

    shot_no: int
    time_range: str
    speaker_raw: str
    speaker: str
    text: str
    is_offscreen: bool = False
    is_pending: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ShotSpec:
    """Single shot specification parsed from a segment block."""

    shot_no: int
    time_range: str
    title: str
    action: str = ""
    dialogues: list[DialogueLine] = field(default_factory=list)
    sound_effect: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MixedSlot:
    """One ordered {{Mixed k}} reference slot for LibTV mixed2video submission."""

    index: int
    slot_tag: str
    slot_type: str
    file_path: str
    filename: str
    media_kind: str
    label: str
    char_id: str = ""
    character_name: str = ""
    shot_no: int | None = None
    frame_role: str = ""
    selection_score: float = 0.0
    matched_keywords: list[str] = field(default_factory=list)
    selection_reason: str = ""
    candidates: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EpisodeSegmentPlan:
    """Complete parsed plan and rendered Mixed prompt for one episode segment."""

    segment_id: str
    segment_no: int
    title: str
    duration: int
    is_pending: bool
    pending_reason: str = ""
    environment_and_texture: str = ""
    visual_style: str = ""
    camera_language: str = ""
    character_looks_raw: str = ""
    performance_core: str = ""
    forbidden_rules: str = ""
    global_settings_raw: dict[str, str] = field(default_factory=dict)
    shots: list[ShotSpec] = field(default_factory=list)
    appearing_chars: list[str] = field(default_factory=list)
    speaking_chars: list[str] = field(default_factory=list)
    offscreen_speaking_chars: list[str] = field(default_factory=list)
    mixed_slots: list[MixedSlot] = field(default_factory=list)
    rendered_prompt: str = ""
    missing_assets: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def image_paths(self) -> list[str]:
        """Ordered image file paths matching mixed_slots order."""
        return [s.file_path for s in self.mixed_slots if s.media_kind == "image"]

    @property
    def audio_paths(self) -> list[str]:
        """Ordered audio file paths matching mixed_slots order."""
        return [s.file_path for s in self.mixed_slots if s.media_kind == "audio"]

    @property
    def video_paths(self) -> list[str]:
        """Ordered video file paths matching mixed_slots order."""
        return [s.file_path for s in self.mixed_slots if s.media_kind == "video"]

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["image_count"] = len(self.image_paths)
        payload["audio_count"] = len(self.audio_paths)
        return payload


@dataclass
class EpisodeBundle:
    """Top-level parsed bundle for an entire episode directory."""

    episode_dir: str
    episode_name: str
    prompt_file: str
    characters: dict[str, CharacterProfile] = field(default_factory=dict)
    segments: list[EpisodeSegmentPlan] = field(default_factory=list)
    ready_segments: list[str] = field(default_factory=list)
    pending_segments: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def get_runnable_segments(
        self, include_pending: bool = False
    ) -> list[EpisodeSegmentPlan]:
        """Return segments eligible for execution based on include_pending."""
        if include_pending:
            return list(self.segments)
        return [seg for seg in self.segments if not seg.is_pending]

    def get_segment(
        self, segment_id: str | int, *, include_pending: bool = False
    ) -> EpisodeSegmentPlan:
        """Look up one segment by ID or number, enforcing pending gate."""
        norm_id = _normalize_segment_id(segment_id)
        for seg in self.segments:
            if seg.segment_id == norm_id:
                if seg.is_pending and not include_pending:
                    raise EpisodeParseError(
                        f"Segment {norm_id} is marked pending (待核，暂缓提交): "
                        f"{seg.pending_reason}. Pass include_pending=True to inspect or run.",
                        details={
                            "segment_id": norm_id,
                            "is_pending": True,
                            "pending_reason": seg.pending_reason,
                        },
                    )
                return seg
        raise EpisodeParseError(
            f"Segment {norm_id} not found in {self.prompt_file}",
            details={"segment_id": norm_id, "available": [s.segment_id for s in self.segments]},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "episode_dir": self.episode_dir,
            "episode_name": self.episode_name,
            "prompt_file": self.prompt_file,
            "characters": {k: v.to_dict() for k, v in self.characters.items()},
            "segments": [s.to_dict() for s in self.segments],
            "ready_segments": list(self.ready_segments),
            "pending_segments": list(self.pending_segments),
            "warnings": list(self.warnings),
        }


def _normalize_segment_id(segment_id: str | int) -> str:
    if isinstance(segment_id, int):
        return f"segment_{segment_id:02d}"
    raw = str(segment_id).strip()
    m = re.match(r"^(?:segment_)?(\d+)$", raw, re.IGNORECASE)
    if m:
        return f"segment_{int(m.group(1)):02d}"
    return raw


def _extract_version(filename: str) -> int:
    m = _VERSION_RE.search(filename)
    return int(m.group(1)) if m else 0


def _char_id_sort_key(char_id: str) -> tuple[int, int, str]:
    m = re.match(r"^C(\d+)([A-Z]*)$", char_id)
    if m:
        return (0, int(m.group(1)), m.group(2))
    m_ep = re.match(r"^EP(\d+)_(.*)$", char_id)
    if m_ep:
        return (1, int(m_ep.group(1)), m_ep.group(2))
    return (2, 0, char_id)


def _read_utf8_text(path: Path) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return path.read_text(encoding=enc)
        except UnicodeDecodeError:
            continue
    raise EpisodeParseError(f"Unable to decode text file as UTF-8/GB18030: {path}")


def _clean_speaker_name(raw_speaker: str) -> tuple[str, bool, bool]:
    is_offscreen = "画外" in raw_speaker
    is_pending = "待核" in raw_speaker
    cleaned = re.sub(r"[（(\[〔][^）)\]〕]*[）)\]〕]", "", raw_speaker)
    cleaned = cleaned.strip(" ：:　\t")
    return cleaned, is_offscreen, is_pending


def _strip_negated_clauses(text: str) -> str:
    return _NEGATION_CLAUSE_RE.sub("", text)


def _after_first_colon(text: str) -> str:
    parts = re.split(r"[：:]", text, maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else text.strip()


def discover_episode_paths(episode_dir: str | Path) -> dict[str, Path | None]:
    """Locate prompt markdown and asset subdirectories inside an episode folder."""
    ep_path = Path(episode_dir).expanduser().resolve()
    if not ep_path.is_dir():
        raise EpisodeParseError(
            f"Episode directory does not exist: {ep_path}",
            details={"episode_dir": str(ep_path)},
        )
    md_candidates = sorted(ep_path.glob("*视频提示词*.md"))
    if not md_candidates:
        md_candidates = sorted(ep_path.glob("*.md"))
    if not md_candidates:
        raise EpisodeParseError(
            f"No episode prompt markdown (*视频提示词*.md) found in {ep_path}",
            details={"episode_dir": str(ep_path)},
        )
    char_dir = ep_path / "人物"
    voice_dir = ep_path / "声线"
    kf_dir = ep_path / "首尾及关键帧"
    return {
        "episode_dir": ep_path,
        "prompt_file": md_candidates[0],
        "char_dir": char_dir if char_dir.is_dir() else None,
        "voice_dir": voice_dir if voice_dir.is_dir() else None,
        "keyframes_dir": kf_dir if kf_dir.is_dir() else None,
    }


def _split_segment_blocks(md_text: str) -> list[dict[str, Any]]:
    lines = md_text.splitlines()
    starts: list[int] = [
        i for i, line in enumerate(lines) if _SEG_HEADER_RE.match(line.strip())
    ]
    if not starts:
        raise EpisodeParseError("No '## segment_XX｜...' sections found in prompt markdown")
    blocks: list[dict[str, Any]] = []
    for idx, s in enumerate(starts):
        e = starts[idx + 1] if idx + 1 < len(starts) else len(lines)
        header = lines[s].strip()
        m = _SEG_HEADER_RE.match(header)
        assert m is not None
        seg_id = m.group(1)
        title = m.group(2).strip()
        dm = _DURATION_RE.search(title)
        duration = max(1, int(dm.group(2)) - int(dm.group(1))) if dm else 5
        blocks.append({
            "segment_id": seg_id,
            "segment_no": int(seg_id.split("_")[1]),
            "title": title,
            "duration": duration,
            "lines": lines[s + 1 : e],
        })
    return blocks


def _parse_segment_globals(seg_lines: list[str]) -> tuple[bool, str, dict[str, str], list[str]]:
    is_pending = False
    pending_reasons: list[str] = []
    globals_map: dict[str, str] = {}
    shot_lines: list[str] = []
    in_shots = False
    current_key: str | None = None
    global_keys = ("基础环境与质感", "视觉风格", "镜头语言", "人物造型", "表演核心", "禁止项")

    for line in seg_lines:
        stripped = line.strip()
        if not in_shots and _SHOT_HEADER_RE.match(stripped):
            in_shots = True
        if in_shots:
            shot_lines.append(line)
            continue
        pm = _PENDING_RE.match(stripped)
        if pm:
            is_pending = True
            pending_reasons.append(pm.group(1).strip())
            continue
        if stripped in ("【全局设定】", ""):
            continue
        matched_key = next((k for k in global_keys if stripped.startswith(f"{k}：") or stripped.startswith(f"{k}:")), None)
        if matched_key:
            current_key = matched_key
            globals_map[current_key] = _after_first_colon(stripped)
        elif current_key:
            globals_map[current_key] = (globals_map[current_key] + "\n" + stripped).strip()
    return is_pending, "；".join(pending_reasons), globals_map, shot_lines


def build_character_registry(
    char_dir: Path | None,
    voice_dir: Path | None,
    segment_blocks: list[dict[str, Any]],
) -> dict[str, CharacterProfile]:
    """Build bidirectional character registry from 声线/, 人物/, and 人物造型."""
    registry: dict[str, CharacterProfile] = {}

    def ensure_char(cid: str, name: str = "") -> CharacterProfile:
        if cid not in registry:
            registry[cid] = CharacterProfile(char_id=cid, name=name or cid)
        elif name and (registry[cid].name == cid or registry[cid].name in GENERIC_FILENAME_TOKENS):
            registry[cid].name = name
        if name and name != registry[cid].name and name not in registry[cid].aliases:
            registry[cid].aliases.append(name)
        return registry[cid]

    if voice_dir and voice_dir.is_dir():
        for vp in sorted(voice_dir.iterdir()):
            if vp.is_file() and vp.suffix.lower() in AUDIO_EXTS:
                m = _CHAR_ID_FILE_RE.match(vp.stem)
                if m:
                    cid, rest = m.group(1), m.group(2)
                    tok = rest.split("_")[0]
                    cname = tok if tok not in GENERIC_FILENAME_TOKENS else ""
                    prof = ensure_char(cid, cname)
                    prof.voice_paths.append(str(vp))

    if char_dir and char_dir.is_dir():
        for ip in sorted(char_dir.iterdir()):
            if not (ip.is_file() and ip.suffix.lower() in IMAGE_EXTS):
                continue
            m_cid = _CHAR_ID_FILE_RE.match(ip.stem)
            m_ep = _EP_ID_FILE_RE.match(ip.stem)
            if m_cid:
                cid, rest = m_cid.group(1), m_cid.group(2)
                tok = rest.split("_")[0]
                cname = tok if tok not in GENERIC_FILENAME_TOKENS else ""
                prof = ensure_char(cid, cname)
                if tok in GENERIC_FILENAME_TOKENS and tok not in prof.aliases:
                    prof.aliases.append(tok)
                prof.image_paths.append(str(ip))
            elif m_ep:
                cid, cname = m_ep.group(1), m_ep.group(2)
                prof = ensure_char(cid, cname)
                prof.image_paths.append(str(ip))

    _scan_character_looks(registry, ensure_char, segment_blocks)
    return dict(sorted(registry.items(), key=lambda kv: _char_id_sort_key(kv[0])))


def _split_look_entries(look_text: str) -> list[tuple[str, str]]:
    """Split a segment's 人物造型 text into (header_hint, clause_text) pairs."""
    if not look_text.strip():
        return []
    raw_parts = re.split(
        r"\n+|；+|(?<=。)\s*(?=[\u4e00-\u9fffA-Za-z0-9]{1,8}(?:（C\d+[A-Z]*）)?[：:])",
        look_text.strip(),
    )
    entries: list[tuple[str, str]] = []
    for part in raw_parts:
        p = part.strip()
        if not p:
            continue
        hm = re.match(r"^([\u4e00-\u9fffA-Za-z0-9_]{1,10}(?:（C\d+[A-Z]*）)?)[：:](.*)$", p, re.S)
        if hm:
            entries.append((hm.group(1).strip(), p))
        else:
            entries.append(("", p))
    return entries


def _scan_character_looks(
    registry: dict[str, CharacterProfile],
    ensure_char: Any,
    segment_blocks: list[dict[str, Any]],
) -> None:
    for blk in segment_blocks:
        _, _, gmap, _ = _parse_segment_globals(blk["lines"])
        look_text = gmap.get("人物造型", "")
        if not look_text:
            continue
        for name, cid in re.findall(r"([\u4e00-\u9fff]{2,5})（(C\d+[A-Z]*)）", look_text):
            ensure_char(cid, name)
        for cid, raw_name in re.findall(r"\b(C\d+[A-Z]*)([\u4e00-\u9fff]{2,4})", look_text):
            name = re.sub(r"[及与和等].*$", "", raw_name)
            if len(name) >= 2 and not any(tok in name for tok in ("保持", "沿用", "穿", "按")):
                ensure_char(cid, name)
        for cid in re.findall(r"\b(C\d+[A-Z]*)\b", look_text):
            ensure_char(cid)
        for hdr, clause in _split_look_entries(look_text):
            if hdr:
                pure_hdr = re.sub(r"（[^）]*）", "", hdr).strip()
                if 2 <= len(pure_hdr) <= 5 and pure_hdr not in ("主要部下", "普通宴会来宾", "派对护卫", "其余后排"):
                    for prof in registry.values():
                        if prof.name == pure_hdr or pure_hdr in prof.aliases:
                            if clause not in prof.look_descriptions:
                                prof.look_descriptions.append(clause)
                            break
    full_episode_text = "\n".join(
        line for blk in segment_blocks for line in blk.get("lines", [])
    )
    honorific_suffixes = ("小姐", "少爷", "先生", "公子", "夫人", "总")
    for prof in registry.values():
        if not re.fullmatch(r"[\u4e00-\u9fff]{3}", prof.name):
            continue
        given = prof.name[-2:]
        if any(
            other.char_id != prof.char_id and given in other.name
            for other in registry.values()
        ):
            continue
        for suffix in honorific_suffixes:
            alias = f"{given}{suffix}"
            if (
                alias in full_episode_text
                and alias not in prof.aliases
                and not any(other.name == alias for other in registry.values())
            ):
                prof.aliases.append(alias)


def _extract_char_look_in_segment(look_text: str, prof: CharacterProfile) -> str:
    matched: list[str] = []
    tokens = [prof.char_id, prof.name] + [
        a for a in prof.aliases if a not in GENERIC_FILENAME_TOKENS
    ]
    for hdr, clause in _split_look_entries(look_text):
        if hdr:
            pure_hdr = re.sub(r"（[^）]*）", "", hdr).strip()
            if pure_hdr == prof.name or prof.char_id in hdr or pure_hdr in prof.aliases:
                matched.append(clause)
            continue
        if any(tok and tok in clause for tok in tokens):
            matched.append(clause)
    return " ".join(matched)


def _parse_shots(shot_lines: list[str]) -> list[ShotSpec]:
    shots: list[ShotSpec] = []
    cur: ShotSpec | None = None
    mode: str | None = None
    for raw_line in shot_lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        sm = _SHOT_HEADER_RE.match(stripped)
        if sm:
            cur = ShotSpec(
                shot_no=int(sm.group(1)),
                time_range=sm.group(2).strip(),
                title=sm.group(3).strip(),
            )
            shots.append(cur)
            mode = None
            continue
        if cur is None:
            continue
        if stripped.startswith(("动作/物理指令：", "动作/物理指令:")):
            mode = "action"
            cur.action = _after_first_colon(stripped)
        elif stripped.startswith(("台词：", "台词:")):
            mode = "dialogue"
            body = _after_first_colon(stripped)
            _append_dialogue_line(cur, body)
        elif stripped.startswith(("音效：", "音效:")):
            mode = "sound"
            cur.sound_effect = _after_first_colon(stripped)
        elif mode == "dialogue":
            _append_dialogue_line(cur, stripped)
        elif mode == "action":
            cur.action = (cur.action + " " + stripped).strip()
        elif mode == "sound":
            cur.sound_effect = (cur.sound_effect + " " + stripped).strip()
    return shots


def _append_dialogue_line(shot: ShotSpec, body: str) -> None:
    if not body or body in ("无台词。", "无台词", "无明确台词。", "无明确台词"):
        return
    if body.startswith("〔") and body.endswith("〕"):
        return
    dm = _DIALOGUE_LINE_RE.match(body)
    if not dm:
        return
    tr, raw_sp, text = (dm.group(1) or "").strip(), dm.group(2).strip(), dm.group(3).strip()
    sp, is_off, is_pend = _clean_speaker_name(raw_sp)
    if not sp:
        return
    shot.dialogues.append(
        DialogueLine(
            shot_no=shot.shot_no,
            time_range=tr,
            speaker_raw=raw_sp,
            speaker=sp,
            text=text,
            is_offscreen=is_off,
            is_pending=is_pend or ("待核" in body),
        )
    )


def _match_profile_by_name(name: str, registry: dict[str, CharacterProfile]) -> CharacterProfile | None:
    for prof in registry.values():
        if name == prof.name or name == prof.char_id or name in prof.aliases:
            return prof
    return None


def _extract_segment_characters(
    shots: list[ShotSpec],
    registry: dict[str, CharacterProfile],
) -> tuple[list[CharacterProfile], list[str], list[str], list[str]]:
    """Extract appearing and speaking characters strictly from shots & dialogue speakers."""
    appearing_ids: set[str] = set()
    speaking_names: list[str] = []
    offscreen_speakers: list[str] = []

    for shot in shots:
        cleaned_action = _OFFSCREEN_CLAUSE_RE.sub("", shot.action)
        visual_text = f"{shot.title} {cleaned_action}"
        for cid, prof in registry.items():
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(cid)}(?![A-Za-z0-9])", visual_text):
                appearing_ids.add(cid)
                continue
            names_to_check = [prof.name] + [
                a for a in prof.aliases if a not in GENERIC_FILENAME_TOKENS
            ]
            if any(n and n in visual_text for n in names_to_check):
                appearing_ids.add(cid)

        for dlg in shot.dialogues:
            if dlg.speaker not in speaking_names:
                speaking_names.append(dlg.speaker)
            if dlg.is_offscreen:
                if dlg.speaker not in offscreen_speakers:
                    offscreen_speakers.append(dlg.speaker)
            else:
                prof = _match_profile_by_name(dlg.speaker, registry)
                if prof is not None:
                    appearing_ids.add(prof.char_id)

    appearing_profiles = sorted(
        (registry[cid] for cid in appearing_ids),
        key=lambda p: _char_id_sort_key(p.char_id),
    )
    appearing_names = [p.name for p in appearing_profiles]
    return appearing_profiles, appearing_names, speaking_names, offscreen_speakers


def _select_character_image(
    prof: CharacterProfile,
    action_text: str,
    char_look_text: str,
) -> tuple[str, float, list[str], str, list[dict[str, Any]]]:
    clean_action = _strip_negated_clauses(action_text)
    clean_look = _strip_negated_clauses(char_look_text)
    candidates: list[dict[str, Any]] = []

    for img_str in prof.image_paths:
        stem = Path(img_str).stem
        parts = [p for p in stem.split("_") if p]
        raw_kws: list[str] = []
        for p in parts:
            if (
                p == prof.char_id
                or p == prof.name
                or p in prof.aliases
                or re.fullmatch(r"v\d+", p, re.IGNORECASE)
                or p in GENERIC_FILENAME_TOKENS
                or p.startswith("EP")
            ):
                continue
            cleaned_kw = re.sub(
                r"(?:单人|正面|侧面|全身|半身|脸部|特写|锚点|直发|身份|阶段|实际图|原生版|原生)",
                "",
                p,
            )
            if cleaned_kw:
                raw_kws.append(cleaned_kw)
        score = 0.0
        matched: list[str] = []
        for kw in raw_kws:
            syns = CLOTHING_SYNONYMS.get(kw, (kw,))
            if any(s in clean_action for s in syns):
                score += 10.0
                matched.append(f"action:{kw}")
            elif any(s in clean_look for s in syns):
                score += 4.0
                matched.append(f"look:{kw}")
            else:
                sub_hits = [
                    key
                    for key, syns in CLOTHING_SYNONYMS.items()
                    if key in kw and any(s in clean_action for s in syns)
                ]
                if sub_hits:
                    score += 8.0
                    matched.append(f"action_sub:{sub_hits[0]}")
                elif any(
                    key in kw and any(s in clean_look for s in syns)
                    for key, syns in CLOTHING_SYNONYMS.items()
                ):
                    score += 3.0
                    matched.append(f"look_sub:{kw}")

        if "全身" in stem or "身份" in stem:
            score += 2.0
        elif "半身" in stem:
            score += 1.0
        elif "特写" in stem or "脸部" in stem or "锚点" in stem:
            score -= 3.0
        if "实际图" in stem or "原生" in stem:
            score += 0.5
        ver = _extract_version(Path(img_str).name)
        score += ver * 0.1
        candidates.append({
            "path": img_str,
            "filename": Path(img_str).name,
            "score": round(score, 2),
            "version": ver,
            "matched_keywords": matched,
        })

    candidates.sort(key=lambda c: (-c["score"], -c["version"], c["filename"]))
    best = candidates[0]
    reason = (
        f"matched={best['matched_keywords']}"
        if best["matched_keywords"]
        else f"default_tier(score={best['score']}, v{best['version']})"
    )
    return best["path"], best["score"], best["matched_keywords"], reason, candidates


def _resolve_segment_keyframe_dir(keyframes_dir: Path, segment_id: str) -> Path | None:
    direct = keyframes_dir / segment_id
    if direct.is_dir():
        return direct
    m = re.search(r"(\d+)$", segment_id)
    if not m:
        return None
    seg_no = int(m.group(1))
    candidates = {
        segment_id.lower(),
        f"segment_{seg_no}",
        f"segment_{seg_no:02d}",
        f"s{seg_no}",
        f"s{seg_no:02d}",
    }
    for sub in sorted(keyframes_dir.iterdir()):
        if sub.is_dir() and sub.name.lower() in candidates:
            return sub
    return None


def _collect_keyframes(
    keyframes_dir: Path | None, segment_id: str
) -> list[dict[str, Any]]:
    if not keyframes_dir or not keyframes_dir.is_dir():
        return []
    seg_dir = _resolve_segment_keyframe_dir(keyframes_dir, segment_id)
    if seg_dir is None:
        return []
    items: list[dict[str, Any]] = []
    for fp in seg_dir.iterdir():
        if not (fp.is_file() and fp.suffix.lower() in IMAGE_EXTS):
            continue
        km = _KEYFRAME_RE.match(fp.stem)
        if km:
            shot_no = int(km.group(1))
            role = km.group(2).strip()
        else:
            shot_no = 999
            role = fp.stem
        role_lower = role.lower()
        if "首帧" in role or "start" in role_lower or "first" in role_lower:
            rank = 0
        elif "尾帧" in role or "end" in role_lower or "last" in role_lower:
            rank = 2
        else:
            rank = 1
        items.append({
            "path": str(fp),
            "filename": fp.name,
            "shot_no": shot_no,
            "role": role,
            "rank": rank,
        })
    items.sort(key=lambda x: (x["shot_no"], x["rank"], x["filename"]))
    return items


def _build_mixed_slots(
    segment_id: str,
    shots: list[ShotSpec],
    look_text: str,
    appearing_profiles: list[CharacterProfile],
    speaking_names: list[str],
    keyframes: list[dict[str, Any]],
    registry: dict[str, CharacterProfile],
) -> tuple[list[MixedSlot], list[dict[str, Any]]]:
    slots: list[MixedSlot] = []
    missing: list[dict[str, Any]] = []
    action_text = " ".join(f"{s.title} {s.action}" for s in shots)

    for prof in appearing_profiles:
        if not prof.image_paths:
            missing.append({
                "asset_type": "character_image",
                "char_id": prof.char_id,
                "character": prof.name,
                "reason": "no character image found in 人物/",
            })
            continue
        char_look = _extract_char_look_in_segment(look_text, prof)
        best_path, score, matched, reason, cands = _select_character_image(
            prof, action_text, char_look
        )
        slots.append(MixedSlot(
            index=0,
            slot_tag="",
            slot_type="character",
            file_path=best_path,
            filename=Path(best_path).name,
            media_kind="image",
            label=f"{prof.name}({prof.char_id})",
            char_id=prof.char_id,
            character_name=prof.name,
            selection_score=round(score, 2),
            matched_keywords=matched,
            selection_reason=reason,
            candidates=cands,
        ))

    if not keyframes:
        missing.append({
            "asset_type": "keyframe",
            "segment_id": segment_id,
            "reason": "no keyframe images found in 首尾及关键帧/",
        })
    for kf in keyframes:
        slots.append(MixedSlot(
            index=0,
            slot_tag="",
            slot_type="keyframe",
            file_path=kf["path"],
            filename=kf["filename"],
            media_kind="image",
            label=f"{segment_id}_镜头{kf['shot_no']:02d}_{kf['role']}",
            shot_no=kf["shot_no"],
            frame_role=kf["role"],
            selection_score=1.0,
            selection_reason=f"sorted({kf['shot_no']}, {kf['role']})",
        ))

    for sp_name in speaking_names:
        prof = _match_profile_by_name(sp_name, registry)
        if prof and prof.voice_paths:
            v_sorted = sorted(
                prof.voice_paths,
                key=lambda p: (-_extract_version(Path(p).name), Path(p).name),
            )
            vp = v_sorted[0]
            slots.append(MixedSlot(
                index=0,
                slot_tag="",
                slot_type="voice",
                file_path=vp,
                filename=Path(vp).name,
                media_kind="audio",
                label=f"{prof.name}_声线参考",
                char_id=prof.char_id,
                character_name=prof.name,
                selection_score=1.0,
                selection_reason=f"voice_match({prof.char_id})",
            ))
        else:
            missing.append({
                "asset_type": "voice",
                "character": sp_name,
                "char_id": prof.char_id if prof else "",
                "reason": "no matching .wav in 声线/",
            })

    for idx, slot in enumerate(slots, start=1):
        slot.index = idx
        slot.slot_tag = f"{{{{Mixed {idx}}}}}"
    return slots, missing


def _render_prompt(
    duration: int,
    globals_map: dict[str, str],
    shots: list[ShotSpec],
    slots: list[MixedSlot],
    registry: dict[str, CharacterProfile],
) -> str:
    shot_title_map = {s.shot_no: s.title for s in shots}
    char_slot_by_id = {s.char_id: s for s in slots if s.slot_type == "character"}
    voice_slot_by_name = {s.character_name: s for s in slots if s.slot_type == "voice"}
    kf_by_shot: dict[int, list[MixedSlot]] = {}
    for s in slots:
        if s.slot_type == "keyframe" and s.shot_no is not None:
            kf_by_shot.setdefault(s.shot_no, []).append(s)

    anchor_lines: list[str] = []
    look_raw = globals_map.get("人物造型", "")
    for s in slots:
        if s.slot_type == "character":
            prof = registry.get(s.char_id)
            look_snip = _extract_char_look_in_segment(look_raw, prof) if prof else ""
            if look_snip:
                brief = re.sub(r"^[^：:]+[：:]", "", look_snip).strip().rstrip("。")
                if "，" in brief and any(
                    other.name in brief and other.char_id != s.char_id
                    for other in registry.values()
                ):
                    parts = [c.strip() for c in brief.split("，") if s.character_name in c or s.char_id in c]
                    if parts:
                        brief = "，".join(parts)
                if len(brief) > 180:
                    brief = brief[:180].rsplit("，", 1)[0]
                anchor_lines.append(f"{s.slot_tag} 锁定{s.character_name}（{s.char_id}）的身份与造型：{brief}。")
            else:
                anchor_lines.append(f"{s.slot_tag} 锁定{s.character_name}（{s.char_id}）的既定角色身份与造型。")
        elif s.slot_type == "keyframe":
            if s.shot_no is None or s.shot_no == 999:
                anchor_lines.append(f"{s.slot_tag} 锁定关键帧 {s.frame_role} 的构图与视觉状态。")
            else:
                stitle = shot_title_map.get(s.shot_no, "")
                t_desc = f"（{stitle}）" if stitle else ""
                anchor_lines.append(f"{s.slot_tag} 锁定镜头{s.shot_no:02d}{s.frame_role}构图与视觉状态{t_desc}。")
        else:
            anchor_lines.append(f"{s.slot_tag} 锁定{s.character_name}本段中文对白的参考声线。")

    global_parts = [
        globals_map[k]
        for k in ("视觉风格", "基础环境与质感", "镜头语言", "表演核心")
        if globals_map.get(k)
    ]
    global_lines = [" ".join(global_parts)] if global_parts else []
    if globals_map.get("禁止项"):
        global_lines.append(f"禁止项：{globals_map['禁止项']}")

    shot_blocks: list[str] = []
    sfx_list: list[str] = []
    for shot in shots:
        kfs = kf_by_shot.get(shot.shot_no, [])
        kf_tags = "、".join(f"{k.frame_role}{k.slot_tag}" for k in kfs)
        kf_prefix = f"参考 {kf_tags}，" if kf_tags else ""
        cleaned_shot_action = _OFFSCREEN_CLAUSE_RE.sub("", shot.action)
        char_refs = [
            f"{prof.name}{char_slot_by_id[cid].slot_tag}"
            for cid, prof in registry.items()
            if cid in char_slot_by_id
            and (prof.name in cleaned_shot_action or cid in cleaned_shot_action)
        ]
        char_note = f"（角色锚定：{'、'.join(char_refs)}）" if char_refs else ""
        lines = [f"镜头{shot.shot_no:02d}（{shot.time_range}｜{shot.title}）：{kf_prefix}{shot.action}{char_note}"]
        if shot.dialogues:
            sp_voices: list[str] = []
            for d in shot.dialogues:
                vs = voice_slot_by_name.get(d.speaker)
                phrase = f"{d.speaker}使用{vs.slot_tag}声线" if vs else ""
                if phrase and phrase not in sp_voices:
                    sp_voices.append(phrase)
            if sp_voices:
                lines.append("，".join(sp_voices) + "清晰说中文对白：")
            for d in shot.dialogues:
                t_tag = f"{d.time_range} " if d.time_range else ""
                lines.append(f"- {t_tag}{d.speaker_raw}：“{d.text}”")
        else:
            lines.append("无台词。")
        shot_blocks.append("\n".join(lines))
        if shot.sound_effect and shot.sound_effect not in sfx_list:
            sfx_list.append(shot.sound_effect)

    sfx_block = "\n".join(sfx_list) if sfx_list else "自然环境音与人声清晰，全程无背景音乐。"
    sections = [
        "【参考素材锚定】\n" + ("\n".join(anchor_lines) if anchor_lines else "（无参考素材）"),
        "【全局设定】\n" + ("\n".join(global_lines) if global_lines else "（无全局设定）"),
        f"【分镜与时间轴（总长{duration}秒）】\n" + "\n".join(shot_blocks),
        "【音效】\n" + sfx_block,
    ]
    return "\n\n".join(sections)


def parse_episode(
    episode_dir: str | Path, *, include_pending: bool = False
) -> EpisodeBundle:
    """Parse an entire episode directory into structured segment plans and Mixed slots."""
    paths = discover_episode_paths(episode_dir)
    ep_dir = paths["episode_dir"]
    prompt_file = paths["prompt_file"]
    assert ep_dir is not None and prompt_file is not None

    md_text = _read_utf8_text(prompt_file)
    blocks = _split_segment_blocks(md_text)
    registry = build_character_registry(paths["char_dir"], paths["voice_dir"], blocks)

    segments: list[EpisodeSegmentPlan] = []
    ready_ids: list[str] = []
    pending_ids: list[str] = []
    bundle_warnings: list[str] = []

    for blk in blocks:
        seg_id = blk["segment_id"]
        is_pending, pending_reason, gmap, shot_lines = _parse_segment_globals(blk["lines"])
        shots = _parse_shots(shot_lines)
        app_profs, app_names, sp_names, off_names = _extract_segment_characters(shots, registry)
        kfs = _collect_keyframes(paths["keyframes_dir"], seg_id)
        slots, missing = _build_mixed_slots(
            seg_id, shots, gmap.get("人物造型", ""), app_profs, sp_names, kfs, registry
        )
        rendered = _render_prompt(blk["duration"], gmap, shots, slots, registry)
        seg_warnings = [
            f"missing {m['asset_type']}: {m.get('character') or m.get('segment_id', '')}"
            for m in missing
        ]
        img_count = sum(1 for sl in slots if sl.media_kind == "image")
        aud_count = sum(1 for sl in slots if sl.media_kind == "audio")
        if img_count > 9:
            seg_warnings.append(
                f"slot_limit_exceeded: image_count={img_count} (>9), upstream model validation or manual trimming may be required"
            )
        if aud_count > 3:
            seg_warnings.append(
                f"slot_limit_exceeded: audio_count={aud_count} (>3), upstream model validation or manual trimming may be required"
            )
        plan = EpisodeSegmentPlan(
            segment_id=seg_id,
            segment_no=blk["segment_no"],
            title=blk["title"],
            duration=blk["duration"],
            is_pending=is_pending,
            pending_reason=pending_reason,
            environment_and_texture=gmap.get("基础环境与质感", ""),
            visual_style=gmap.get("视觉风格", ""),
            camera_language=gmap.get("镜头语言", ""),
            character_looks_raw=gmap.get("人物造型", ""),
            performance_core=gmap.get("表演核心", ""),
            forbidden_rules=gmap.get("禁止项", ""),
            global_settings_raw=gmap,
            shots=shots,
            appearing_chars=app_names,
            speaking_chars=sp_names,
            offscreen_speaking_chars=off_names,
            mixed_slots=slots,
            rendered_prompt=rendered,
            missing_assets=missing,
            warnings=seg_warnings,
        )
        segments.append(plan)
        if is_pending:
            pending_ids.append(seg_id)
        else:
            ready_ids.append(seg_id)

    if not include_pending and pending_ids:
        bundle_warnings.append(
            f"{len(pending_ids)} pending segment(s) marked 待核，暂缓提交: {', '.join(pending_ids)}"
        )

    return EpisodeBundle(
        episode_dir=str(ep_dir),
        episode_name=ep_dir.name,
        prompt_file=str(prompt_file),
        characters=registry,
        segments=segments,
        ready_segments=ready_ids,
        pending_segments=pending_ids,
        warnings=bundle_warnings,
    )


def get_segment_plan(
    episode_dir: str | Path,
    segment_id: str | int,
    *,
    include_pending: bool = False,
) -> EpisodeSegmentPlan:
    """Parse episode and return one segment plan, enforcing the pending gate."""
    bundle = parse_episode(episode_dir, include_pending=include_pending)
    return bundle.get_segment(segment_id, include_pending=include_pending)


def list_episode_segments(
    episode_dir: str | Path, *, include_pending: bool = True
) -> list[dict[str, Any]]:
    """Return lightweight metadata summary for segments in an episode directory."""
    bundle = parse_episode(episode_dir, include_pending=include_pending)
    selected = bundle.get_runnable_segments(include_pending=include_pending)
    return [
        {
            "segment_id": s.segment_id,
            "segment_no": s.segment_no,
            "title": s.title,
            "duration": s.duration,
            "is_pending": s.is_pending,
            "pending_reason": s.pending_reason,
            "appearing_chars": list(s.appearing_chars),
            "speaking_chars": list(s.speaking_chars),
            "slot_count": len(s.mixed_slots),
            "image_count": len(s.image_paths),
            "audio_count": len(s.audio_paths),
            "missing_count": len(s.missing_assets),
        }
        for s in selected
    ]
