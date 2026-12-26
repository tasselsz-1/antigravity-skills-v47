"""Physical-cut and clean-frame contracts shared by the P1 packers."""
from __future__ import annotations

import csv
import math
import re
from collections import defaultdict
from pathlib import Path

from ext_collab.common import sha256_file

_MEDIA = {".jpg", ".jpeg", ".png", ".webp"}
_SEG = re.compile(r"(?:^|[^a-z0-9])(?:segment|seg)_(\d+)(?![a-z0-9])", re.I)
_SHOT = re.compile(r"(?:^|[^a-z0-9])(?:shot_|镜头)(\d+)(?![a-z0-9])", re.I)
_SLOT = re.compile(r"(?:^|[_-])(first|middle|mid|last|tail|end)(?=$|[_-])", re.I)


def _number(regex, value):
    match = regex.search(str(value))
    return int(match[1]) if match else None


def _slot(stem):
    match = _SLOT.search(stem)
    if match:
        return {"mid": "middle", "tail": "last", "end": "last"}.get(match[1].lower(), match[1].lower())
    for label, slot in (("首帧", "first"), ("中帧", "middle"), ("尾帧", "last"), ("末帧", "last")):
        if label in stem:
            return slot
    return re.sub(r"[_-]*(?:净参考|clean(?:_ref)?)$", "", stem, flags=re.I).rsplit("_", 1)[-1]


def clean_frame_sources(directory, *, segments=(), segment_ids=(), shot_ids=(), all_frames=False):
    """Return preferred attachments and all valid aliases. Segment-prefixed shot IDs are local."""
    directory = Path(directory)
    if not directory.is_dir():
        return [], []
    mapping = {
        _number(_SEG, row["segment"]): [_number(_SHOT, sid) for sid in row.get("shot_ids", [])]
        for row in segments
    }
    allowed_segs = set(mapping) | {_number(_SEG, item) for item in segment_ids}
    allowed_shots = {sid for values in mapping.values() for sid in values} | {_number(_SHOT, item) for item in shot_ids}
    allowed_segs.discard(None)
    allowed_shots.discard(None)
    found = []
    for path in directory.iterdir():
        if path.suffix.lower() not in _MEDIA or not path.is_file() or not path.stat().st_size:
            continue
        seg, shot = _number(_SEG, path.stem), _number(_SHOT, path.stem)
        if not all_frames and ((seg is not None and seg not in allowed_segs)
                               or (seg is None and shot not in allowed_shots)):
            continue
        if (
            not all_frames
            and seg is not None
            and shot is not None
            and mapping.get(seg)
            and not (0 < shot <= len(mapping[seg]))
            and shot not in mapping[seg]
        ):
            continue
        if seg is None:
            logical_shot = ("shot", shot) if shot is not None else ("name", path.stem)
        elif shot is not None and 0 < shot <= len(mapping.get(seg, [])) and mapping[seg][shot - 1] is not None:
            logical_shot = ("shot", mapping[seg][shot - 1])
        else:
            logical_shot = ("segment", seg, shot)
        rank = 0 if re.match(r"seg_\d+_shot_\d+", path.stem, re.I) else (1 if seg is not None else 2)
        found.append((rank, path.name.casefold(), path, logical_shot, _slot(path.stem)))
    chosen = {}
    aliases = []
    for _, _, path, shot, slot in sorted(found):
        aliases.append(path)
        chosen.setdefault((shot, slot, sha256_file(path)), path)
    return list(chosen.values()), aliases


def cuts_path(paths):
    options = [paths.analysis_dir / "cuts.csv", paths.work_dir / "cuts.csv"]
    present = [p for p in options if p.is_file()]
    if len(present) == 2 and cut_rows(present[0]) != cut_rows(present[1]):
        raise ValueError("原片分析和在制工作区存在不同的 cuts.csv，请核对切段锁")
    return present[0] if present else None


def cut_rows(path):
    if path is None:
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not {"segment", "start_sec", "end_sec"} <= set(reader.fieldnames or []):
            raise ValueError(f"cuts.csv 缺少段界列：{path}")
        rows = list(reader)
    if not rows:
        raise ValueError(f"预切 cuts.csv 为空：{path}")
    return rows


def _bounds(row):
    start, end = (float(row[key]) for key in ("start_sec", "end_sec"))
    if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
        raise ValueError("段界必须为有限、递增的秒数")
    return start, end


def cut_ranges(rows):
    grouped = defaultdict(list)
    seen_closed = set()
    prev_sid = None
    for row in rows:
        sid = row["segment"]
        if sid != prev_sid:
            if prev_sid is not None:
                seen_closed.add(prev_sid)
            if sid in seen_closed:
                raise ValueError(f"cuts.csv 存在非连续重复段号：{sid}")
            prev_sid = sid
        grouped[sid].append(_bounds(row))
    ranges = {}
    for sid, stamps in grouped.items():
        ordered = sorted(stamps)
        for (_, prev_end), (cur_start, _) in zip(ordered, ordered[1:]):
            if cur_start < prev_end - 0.002:
                raise ValueError(f"cuts.csv 段 {sid} 内部区间存在重叠：{prev_end} > {cur_start}")
            if cur_start > prev_end + 0.002:
                raise ValueError(f"cuts.csv 段 {sid} 内部区间存在断档：{prev_end} < {cur_start}")
        ranges[sid] = (ordered[0][0], ordered[-1][1])
    return ranges


def in_part_cuts(rows, part):
    bounds = cut_ranges(rows)
    lower, upper = part["start_sec"], part["end_sec"]
    included = set()
    for sid, (start, end) in bounds.items():
        if start >= upper - .001 or end <= lower + .001:
            continue
        if start < lower - .001 or end > upper + .001:
            raise ValueError(f"W2 窗口切到了已有锁定段 {sid} 的内部")
        included.add(sid)
    return [row for row in rows if row["segment"] in included]


def check_cut_alignment(rows, segments):
    actual = cut_ranges(rows)
    expected = {seg["segment"]: _bounds(seg) for seg in segments}
    if list(actual) != list(expected) or any(
        abs(a - b) > .002 for sid in expected for a, b in zip(actual[sid], expected[sid])
    ):
        raise ValueError(f"cuts.csv 的段号、次序或时间边界与导演圣经不一致：{actual} vs {expected}")
