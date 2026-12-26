"""Episode-level P2 selections and evidence for reusing an existing P4 image asset."""
from __future__ import annotations

import os
import re
import sqlite3
import sys
import tempfile
import threading
from collections import defaultdict
from contextlib import closing, nullcontext
from pathlib import Path

from PIL import Image, ImageChops

from ext_collab.common import read_json, sha256_file, utc_now_iso, write_json_atomic, write_text_atomic
from ext_collab.official_gemini_ledger import _ledger_lock

PNG_HEADER = b"\x89PNG\r\n\x1a\n"
_SEGMENT = re.compile(r"(?:segment[\s_-]*|段落?\s*|第\s*(?=\d+\s*段))(\d+)", re.I)
_MODE = re.compile(r"(?<![a-z0-9])(I2V|R2V)(?![a-z0-9])", re.I)
_WRITE_LOCK = threading.RLock()


def convert_jpg_to_true_png(src, dst) -> Path:
    """Losslessly encode the decoded pixels; publish only a verified complete PNG."""
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=".p2_png_")
    try:
        with os.fdopen(fd, "wb") as stream, Image.open(src) as im:
            if im.mode == "CMYK":
                im = im.convert("RGB")
            im.save(stream, format="PNG")
            stream.flush()
            os.fsync(stream.fileno())
        with open(tmp, "rb") as stream:
            if stream.read(8) != PNG_HEADER:
                raise ValueError("输出缺少 PNG 魔数头")
        with Image.open(tmp) as im:
            im.verify()
        os.replace(tmp, dst)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return dst


def _file(paths, value, base=None):
    if not value:
        return None
    p = Path(value)
    bases = (base, paths.project_dir, paths.work_dir, paths.delivery_dir)
    candidates = [p] if p.is_absolute() else [Path(b) / p for b in bases if b is not None]
    for item in candidates:
        resolved = item.resolve()
        if resolved.is_relative_to(paths.project_dir.resolve()) and resolved.is_file():
            return resolved
    return None


def _db_path(explicit):
    candidate = explicit or os.environ.get("GFLOW_DB_PATH")
    if candidate:
        p = Path(candidate).expanduser()
        return p.resolve() if p.is_file() else None
    if sys.platform == "win32":
        root = Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData/Local")
    elif sys.platform == "darwin":
        root = Path.home() / "Library/Application Support"
    else:
        root = Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share")
    p = Path(os.getenv("GFLOW_CLI_HOME") or root / "ffroliva/gflow-cli") / "gflow.db"
    return p.resolve() if p.is_file() else None


def _db_matches(db, profile, project, media):
    if db is None:
        return True
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(assets)")}
        keys = [next((key for key in choices if key in columns), None) for choices in (
            ("profile_name", "flow_profile", "profile"), ("flow_project_id", "project_id"),
            ("flow_media_id", "media_id", "uuid"),
        )]
        if not all(keys):
            return False
        clauses = [f"{key}=?" for key in keys]
        if "kind" in columns:
            clauses.append("kind='image'")
        if "status" in columns:
            clauses.append("status='ready'")
        query = "SELECT 1 FROM assets WHERE " + " AND ".join(clauses) + " LIMIT 1"
        return conn.execute(query, (profile, project, media)).fetchone() is not None


def _segment(value):
    m = _SEGMENT.search(str(value))
    if m:
        return int(m.group(1))
    return int(value) if str(value).isdigit() else None


def _modes(paths):
    """Ambiguous per-segment specifications fail closed."""
    modes = defaultdict(set)
    name = f"{paths.episode}_视频提示词.md"
    files = {p.resolve() for d in (paths.delivery_dir, paths.work_dir) for p in d.rglob(name)
             if p.resolve().is_relative_to(paths.project_dir.resolve()) and "_p2_inbox" not in p.parts}
    for path in sorted(files):
        current = None
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            num = _segment(line)
            if num is not None:
                current = num
            elif re.match(r"^#{1,2}\s", line):
                current = None
            if current is not None:
                modes[current].update(mode.upper() for mode in _MODE.findall(line))
    return {n: next(iter(found)) if len(found) == 1 else "UNKNOWN" for n, found in modes.items()}


def _states(paths):
    by_unit = defaultdict(list)
    stale = defaultdict(set)
    tiles = {}
    for path in sorted(paths.work_dir.rglob("flow_image_state.json")):
        if ("_p2_inbox" in path.parts or not path.resolve().is_relative_to(paths.work_dir.resolve())
                or not (path.parent.name.startswith("_flow_") or path.parent.name == "flow_work"
                        or path.parent.name.startswith("批次"))):
            continue
        state = read_json(path)
        root_pid = state.get("flow_project_id")
        root_profile = state.get("flow_profile") or state.get("profile")
        root_tiles = state.get("flow_project_tiles")
        if root_pid and type(root_tiles) is int and root_tiles >= 0:
            tiles[root_profile, root_pid] = max(tiles.get((root_profile, root_pid), 0), root_tiles)
        for pid, values in (state.get("stale_media_uuids") or {}).items():
            if isinstance(values, list):
                stale[pid].update(str(x).lower() for x in values)
        for uid, entry in state.get("jobs", {}).items():
            if not isinstance(entry, dict):
                continue
            pid = entry.get("project_id") or root_pid
            profile = entry.get("profile") or root_profile
            snapshot = entry.get("project_tiles_snapshot")
            if pid == root_pid and (not root_profile or root_profile == profile):
                snapshot = state.get("flow_project_tiles", snapshot)
            if isinstance(snapshot, int) and not isinstance(snapshot, bool) and snapshot >= 0:
                tiles[profile, pid] = max(tiles.get((profile, pid), 0), snapshot)
            uid = re.sub(r"_remedy\d*$", "", str(uid))
            by_unit[uid].append((entry, path.parent, profile, pid))
    return by_unit, stale, tiles


def _snapshot(tiles, profile, project, original):
    evidence = [original, tiles.get((profile, project)), tiles.get((None, project))]
    return max((n for n in evidence if type(n) is int and n >= 0), default=None)


def _is_local(source):
    value = str(source or "").lower()
    return any(s in value for s in ("本地合成", "二次合成", "手动改图", "人工改图", "本地改图",
                                    "手工改图", "local_edit", "composit", "manual_edit"))


def _same_pixels(raw, final):
    with Image.open(raw) as a, Image.open(final) as b:
        if a.size != b.size:
            return False
        dif = ImageChops.difference(a.convert("RGBA"), b.convert("RGBA"))
        return all(maximum == 0 for _, maximum in dif.getextrema())


def _validate(paths, row, stale, db):
    final = _file(paths, row["final_png_path"])
    raw = _file(paths, row["raw_candidate_path"])
    final_ok = False
    if final:
        with final.open("rb") as f:
            final_ok = f.read(8) == PNG_HEADER
        digest = sha256_file(final)
        final_ok = final_ok and digest == row["final_png_sha256"]
    raw_ok = bool(raw and row["raw_candidate_sha256"] and sha256_file(raw) == row["raw_candidate_sha256"])
    local = _is_local(row["selected_source"])
    if final_ok and raw_ok and not local and not _same_pixels(raw, final):
        row["selected_source"] = "本地合成"
        local = True
    if local or not final_ok or not raw_ok:
        row["selected_media_id"] = None
    if not final_ok and row["status"] in {"FINALIZED", "SAVED"}:
        row["status"] = "NEEDS_USER_REVIEW"
    profile, project, media = row["flow_profile"], row["flow_project_id"], row["selected_media_id"]
    n = row["project_tiles_snapshot"]
    media_ok = bool(media and profile and project and media.lower() not in stale
                    and _db_matches(db, profile, project, media))
    gates = {
        "project": bool(profile and project),
        "mode": row["p4_mode"] == "I2V",
        "tiles": type(n) is int and 0 <= n <= 80,
        "source": final_ok and raw_ok and not local and row["status"] in {"FINALIZED", "SAVED"},
        "media": media_ok,
    }
    messages = {"project": "缺少账号或项目归属", "mode": "模式非 I2V 或未确认",
                "tiles": "项目格数超限或未知", "source": "定稿或原始候选未通过来源核验",
                "media": "站内媒体缺失、已失效或归属不符"}
    row.update(p4_gates=gates, p4_zero_upload_eligible=all(gates.values()),
               p4_gate_reason="符合复用条件" if all(gates.values()) else "；".join(messages[k] for k in gates if not gates[k]))
    return row


def _empty(uid):
    return dict(unit_id=uid, batch_id="", wave=None, status="PENDING", selected_source="",
                final_png_path=None, final_png_sha256=None, raw_candidate_path=None, raw_candidate_sha256=None,
                flow_profile=None, flow_project_id=None, project_tiles_snapshot=None, selected_media_id=None,
                p4_mode="UNKNOWN", pick_index=None)


def _render(doc):
    cols = ("unit_id", "batch_id", "wave", "status", "pick_index", "selected_source", "flow_profile",
            "flow_project_id", "project_tiles_snapshot", "selected_media_id", "p4_mode", "p4_zero_upload_eligible",
            "p4_gate_reason", "final_png_path", "final_png_sha256", "raw_candidate_path", "raw_candidate_sha256", "updated_at")
    def cell(value):
        return str(value if value is not None else "—").replace("|", "\\|").replace("\n", " ")
    lines = [f"# {doc['episode']} P2 定稿与 P4 复用资产台账", "", "| " + " | ".join(cols) + " |",
             "| " + " | ".join("---" for _ in cols) + " |"]
    for row in doc["units"].values():
        lines.append("| " + " | ".join(cell(row[k]) for k in cols) + " |")
    return "\n".join(lines) + "\n"


class P2AssetLedger:
    def __init__(self, paths, *, gflow_db_path=None):
        self.paths = paths
        self.path = paths.work_dir / "p2_p4_asset_ledger.json"
        self.markdown_path = paths.work_dir / f"{paths.episode}_P2定稿与P4复用资产台账.md"
        self.db = _db_path(gflow_db_path)

    def read(self):
        return read_json(self.path, {"version": 1, "episode": self.paths.episode, "units": {}, "updated_at": None})

    def _publish(self, doc):
        doc["units"] = dict(sorted(doc["units"].items()))
        doc["updated_at"] = utc_now_iso()
        # JSON is the canonical commit. A sync after interruption regenerates its Markdown view.
        write_json_atomic(self.path, doc)
        write_text_atomic(self.markdown_path, _render(doc))

    def record_unit_selection(self, unit_id, *, batch_id, wave, selected_source, final_png_path,
                              raw_candidate_path=None, flow_profile=None, flow_project_id=None,
                              project_tiles_snapshot=None, selected_media_id=None, p4_mode=None,
                              pick_index=None, status="SAVED", stale_media_ids=()):
        if not unit_id or not batch_id or status not in {"SAVED", "FINALIZED"}:
            raise ValueError("定稿必须提供有效的单元、批次与状态")
        if pick_index is not None and (type(pick_index) is not int or not 1 <= pick_index <= 4):
            raise ValueError("选图索引应在 1 到 4")
        paths = self.paths
        final = _file(paths, final_png_path)
        if not final:
            raise ValueError("找不到项目内定稿 PNG")
        paths.work_dir.mkdir(parents=True, exist_ok=True)
        with _WRITE_LOCK, _ledger_lock(self.path):
            states, stale, tiles = _states(paths)
            raw = _file(paths, raw_candidate_path)
            if raw_candidate_path and raw is None:
                raise ValueError("找不到项目内原始候选")
            modes = _modes(paths)
            segment = _segment(unit_id)
            mode = modes.get(segment, p4_mode or "UNKNOWN")
            project_tiles_snapshot = _snapshot(tiles, flow_profile, flow_project_id, project_tiles_snapshot)
            if selected_media_id and states.get(unit_id) and not _is_local(selected_source):
                found = _selection_from_state(paths, states[unit_id], final)
                if (not raw or found.get("raw_candidate_sha256") != sha256_file(raw)
                        or found.get("selected_media_id") != selected_media_id
                        or found.get("flow_profile") != flow_profile
                        or found.get("flow_project_id") != flow_project_id):
                    selected_media_id = None
            row = dict(unit_id=unit_id, batch_id=batch_id, wave=wave, selected_source=selected_source,
                       final_png_path=str(final), final_png_sha256=sha256_file(final),
                       raw_candidate_path=str(raw) if raw else None, raw_candidate_sha256=sha256_file(raw) if raw else None,
                       flow_profile=flow_profile, flow_project_id=flow_project_id, project_tiles_snapshot=project_tiles_snapshot,
                       selected_media_id=selected_media_id, p4_mode=str(mode).upper(), pick_index=pick_index, status=status)
            row["mode_from_prompt"] = segment in modes
            row["recorded_stale_media_ids"] = sorted({str(x).lower() for x in stale_media_ids})
            excluded = stale[flow_project_id].union(row["recorded_stale_media_ids"])
            _validate(paths, row, excluded, self.db)
            if row["status"] != status:
                raise ValueError("定稿必须为真实 PNG")
            row["updated_at"] = utc_now_iso()
            doc = self.read()
            doc["units"][unit_id] = row
            self._publish(doc)
            return row


def _unit_id(job):
    uid = job.get("unit") or job.get("unit_id")
    if not uid and all(job.get(k) for k in ("segment_id", "shot_id", "frame_type")):
        uid = "_".join(str(job[k]) for k in ("segment_id", "shot_id", "frame_type"))
    return str(uid or job.get("frame_id") or job.get("id") or job.get("segment") or "").strip()


def _selection_from_state(paths, entries, final):
    matches = {}
    for entry, base, profile, project in entries:
        chosen = entry.get("pick_index") or entry.get("selected_index")
        for pos, cand in enumerate(entry.get("candidates") or [], 1):
            if not isinstance(cand, dict):
                continue
            idx = cand.get("index", pos)
            if chosen is not None and str(chosen) != str(idx):
                continue
            raw = _file(paths, cand.get("local_path") or cand.get("path"), base)
            media = cand.get("media_id")
            if not raw or not media or not profile or not project:
                continue
            digest = sha256_file(raw)
            expected = cand.get("sha256") or entry.get("raw_candidate_sha256")
            if expected and str(expected).upper() != digest:
                continue
            if not _same_pixels(raw, final):
                continue
            matches[profile, project, media] = dict(flow_profile=profile, flow_project_id=project,
                selected_media_id=media, raw_candidate_path=str(raw), raw_candidate_sha256=digest,
                selected_source="Flow 候选", pick_index=int(idx))
    if len(matches) == 1:
        return next(iter(matches.values()))
    return {}


def _scan_unit(paths, uid, job, batch, row, category, entries):
    if category.get("batch", row["batch_id"]) != row["batch_id"]:
        raise ValueError(f"{uid} 的审核分类批次与 jobs.json 不符")
    unit_dir = Path(job.get("output_dir") or uid)
    if not unit_dir.is_absolute():
        unit_dir = batch / unit_dir
    result_file = unit_dir / "result.json"
    if category.get("attempt") == "补救":
        result_file = unit_dir / "补救" / "result.json"
    result_path = _file(paths, result_file)
    result = read_json(result_path, {}) if result_path else {}
    if result and result.get("unit", uid) != uid:
        raise ValueError(f"{uid} 的保存凭据与作业不符")
    approved = category.get("category") == "审核通过"
    target = category.get("formal_path") or job.get("target_path") or job.get("formal_path") or job.get("output_path")
    formal = _file(paths, target, paths.project_dir)
    saved = _file(paths, result.get("png") or category.get("png"), unit_dir)
    final = formal if approved else saved
    if approved:
        row["status"] = "FINALIZED" if formal else "NEEDS_USER_REVIEW"
    elif category or result.get("error"):
        row["status"] = "NEEDS_USER_REVIEW"
    elif saved and result.get("png_sha256"):
        row["status"] = "SAVED"
    if not final:
        return
    digest = sha256_file(final)
    reference = (category.get("sha256") if approved else result.get("png_sha256")) or row.get("final_png_sha256")
    row.update(final_png_path=str(final), final_png_sha256=digest)
    source = category.get("selected_source") or job.get("selected_source") or row.get("selected_source")
    if _is_local(source):
        row.update(selected_source=source, selected_media_id=None)
    elif reference and str(reference).upper() != digest:
        row.update(selected_source="手动改图", selected_media_id=None, status="NEEDS_USER_REVIEW")
    elif entries:
        found = _selection_from_state(paths, entries, final)
        if found:
            row.update(found)
        else:
            row.update(selected_media_id=None, raw_candidate_path=None, raw_candidate_sha256=None,
                       selected_source="来源未确认", pick_index=None)


def sync_episode_ledger(paths, *, gflow_db_path=None, write=True):
    ledger = P2AssetLedger(paths, gflow_db_path=gflow_db_path)
    if write:
        paths.work_dir.mkdir(parents=True, exist_ok=True)
    with _WRITE_LOCK, (_ledger_lock(ledger.path) if write else nullcontext()):
        doc = ledger.read()
        states, stale, tiles = _states(paths)
        classification = read_json(paths.work_dir / "当前制作审核分类.json", {})
        modes = _modes(paths)
        now = utc_now_iso()
        seen = set()
        for p in sorted(paths.batches_dir.glob("批次*/jobs.json")):
            if _file(paths, p) is None:
                raise ValueError("批次清单超出项目目录")
            jobs_doc = read_json(p)
            jobs = jobs_doc.get("jobs") if isinstance(jobs_doc, dict) else jobs_doc
            if not isinstance(jobs, list):
                raise ValueError(f"{p} 缺少 jobs 列表")
            meta = jobs_doc if isinstance(jobs_doc, dict) else {}
            for job in jobs:
                uid = _unit_id(job)
                if not uid or uid in seen:
                    raise ValueError(f"批次缺少单元编号或编号重复: {uid}")
                seen.add(uid)
                previous = doc["units"].get(uid, {})
                row = {**_empty(uid), **previous, "batch_id": meta.get("batch_id", p.parent.name),
                       "wave": job.get("wave", meta.get("wave", previous.get("wave")))}
                _scan_unit(paths, uid, job, p.parent, row, classification.get(uid, {}), states.get(uid, []))
                number = _segment(job.get("segment") or job.get("segment_id") or uid)
                fallback_mode = job.get("p4_mode") or ("UNKNOWN" if row.get("mode_from_prompt") else row["p4_mode"])
                row["p4_mode"] = modes.get(number, str(fallback_mode).upper())
                row["mode_from_prompt"] = number in modes
                doc["units"][uid] = row
        for uid, row in doc["units"].items():
            project = row["flow_project_id"]
            row["project_tiles_snapshot"] = _snapshot(tiles, row["flow_profile"], project, row.get("project_tiles_snapshot"))
            if uid not in seen and row.get("mode_from_prompt"):
                row["p4_mode"] = modes.get(_segment(uid), "UNKNOWN")
            excluded = stale[project].union(row.get("recorded_stale_media_ids", []))
            _validate(paths, row, excluded, ledger.db)
            row["updated_at"] = now
        if write:
            ledger._publish(doc)
        else:
            doc["updated_at"] = now
        return doc
