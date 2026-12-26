"""Validate portable P2 packages and publish their batches before queue admission."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import uuid
import zipfile

from .common import EpisodePaths, sha256_file, write_json_atomic
from .historical_profiles import (
    VALID_HISTORICAL_PROFILES,
    infer_aspect_for_profile,
    normalize_historical_profile,
    resolve_historical_profile,
)
from .p2_asset_ledger import sync_episode_ledger


BATCH_OPS = Path(__file__).resolve().parents[2] / ".agents/skills/video-recreation/scripts/batch_ops.py"
MAX_ZIP_BYTES = 500 * 1024**2
MAX_EXPANDED_BYTES = 2 * 1024**3
MAX_MEMBERS = 12000
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
PACK_SUFFIXES = IMAGE_SUFFIXES | {".json", ".txt", ".md", ".csv", ".srt", ".wav", ".mp4"}
REF_LISTS = ("refs", "image_refs", "reference_images", "ref_images", "architecture_refs",
             "explicit_architecture_refs", "multi_character_sources", "_manifest_refs")
REF_FIELDS = ("source_frame", "scene_source_frame", "source_image", "prototype_photo_ref",
              "historical_photo_ref", "history_ref", "portrait_ref", "scene_ref",
              "character_ref", "multi_character_composite_ref")
PROMPTS = ("image_prompt", "prompt", "full_prompt", "prompt_en", "positive_prompt")
_publish_lock = threading.RLock()


class InvalidPackage(ValueError):
    def __init__(self, code, detail="", *, missing=()):
        super().__init__(detail or code)
        self.code = code
        self.missing = list(missing)


def _json(path):
    if path.stat().st_size > 32 * 1024**2:
        raise InvalidPackage("JSON_TOO_LARGE", path.name)
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _component(value):
    if (not isinstance(value, str) or not value or len(value) > 200
            or value in (".", "..") or value.endswith((" ", "."))
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', value)
            or PureWindowsPath(value).is_reserved()):
        raise InvalidPackage("INVALID_NAME", "包中含无效路径或标识符")
    return value


def _under(path, root):
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(Path(root).resolve()):
        raise InvalidPackage("OUTSIDE_PROJECT", "路径不在允许的目录内")
    return resolved


def _episode_scope(path, paths):
    path = _under(path, paths.project_dir)
    relative = path.relative_to(paths.project_dir.resolve()).parts
    roots = (("分集",), ("中间文件", "在制工作区"), ("中间文件", "原片分析"))
    for prefix in roots:
        if tuple(relative[:len(prefix)]) == prefix and relative[len(prefix):len(prefix)+1] != (paths.episode,):
            raise InvalidPackage("WRONG_EPISODE", "路径属于其他单集")
    return path


def _zip_parts(name):
    parts = name.replace("\\", "/").removesuffix("/").split("/")
    for part in parts:
        _component(part)
    return parts


def _extract(stream, root):
    with zipfile.ZipFile(stream) as package:
        entries = package.infolist()
        if len(entries) > MAX_MEMBERS or sum(x.file_size for x in entries) > MAX_EXPANDED_BYTES:
            raise InvalidPackage("ARCHIVE_TOO_LARGE")
        seen = set()
        for info in entries:
            parts = _zip_parts(info.orig_filename)
            key = "/".join(parts).casefold()
            if key in seen:
                raise InvalidPackage("DUPLICATE_MEMBER")
            seen.add(key)
            kind = stat.S_IFMT(info.external_attr >> 16)
            if info.flag_bits & 1 or kind not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise InvalidPackage("UNSUPPORTED_ARCHIVE_MEMBER")
            dest = root.joinpath(*parts)
            if info.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            if dest.suffix.lower() not in PACK_SUFFIXES:
                raise InvalidPackage("UNSUPPORTED_FILE_TYPE", dest.suffix)
            if dest.suffix.lower() == ".json" and dest.name.casefold() not in {"jobs.json", "待生图帧清单.json"}:
                # Project-local scans must never discover audit receipts or Flow state supplied by a ZIP.
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with package.open(info) as src, dest.open("xb") as out:
                shutil.copyfileobj(src, out, length=1024**2)


def _layout(source, paths):
    # Accept a work directory, a single wrapped package, or a selected batch directory.
    root = source
    for _ in range(5):
        batches = sorted((root / "生成批次").glob("批次*/jobs.json"))
        if not batches and root.name == "生成批次":
            batches = sorted(root.glob("批次*/jobs.json"))
        if batches:
            return "existing_batches", root, batches
        if (root / "待生图帧清单.json").is_file():
            return "p1_full_pack", root, []
        if (root / "jobs.json").is_file():
            if (root.parent.resolve() == paths.batches_dir.resolve()
                    or (root / "refs").is_dir()):
                return "standalone_jobs_pack", root, [root / "jobs.json"]
            raise InvalidPackage("MISSING_REFS_DIR", missing=["refs/"])
        work = root / "中间文件" / "在制工作区" / paths.episode
        if work.is_dir():
            root = work
            continue
        children = list(root.iterdir())
        if len(children) != 1 or not children[0].is_dir():
            break
        root = children[0]
    raise InvalidPackage("UNRECOGNIZED_PACKAGE", "缺少待生图帧清单或批次 jobs.json")


def _rows(doc):
    rows = doc
    if isinstance(doc, dict):
        rows = next((doc[k] for k in ("jobs", "units", "tasks", "items", "frames")
                     if k in doc), None)
    if not isinstance(rows, list) or not rows or any(not isinstance(x, dict) for x in rows):
        raise InvalidPackage("INVALID_JOBS", "jobs 应为非空对象数组")
    return rows


def _unit(job):
    uid = job.get("unit") or job.get("unit_id") or job.get("frame_id") or job.get("id")
    if not uid and all(job.get(k) for k in ("segment_id", "shot_id", "frame_type")):
        uid = "_".join(job[k] for k in ("segment_id", "shot_id", "frame_type"))
    return _component(uid)


def _asset(name, bases, boundary, suffixes, paths):
    if not isinstance(name, str) or not name:
        raise InvalidPackage("INVALID_ASSET_PATH")
    parts = name.replace("\\", "/")
    if ".." in parts.split("/") or parts.startswith("//"):
        raise InvalidPackage("OUTSIDE_PROJECT")
    path = Path(parts)
    if path.suffix.lower() not in suffixes:
        raise InvalidPackage("INVALID_ASSET_TYPE", path.name)
    for base in bases:
        candidate = _under(base / path, boundary)
        if candidate.is_file():
            return _episode_scope(candidate, paths)
    raise InvalidPackage("MISSING_ASSETS", missing=[name])


def _resolve_profile_and_aspect(job, meta=None):
    """Extract canonical historical remake_profile and aspect_ratio without touching Flow account profiles."""
    meta = meta if isinstance(meta, dict) else {}
    raw_profile = (
        job.get("remake_profile")
        or job.get("profile")
        or meta.get("remake_profile")
        or meta.get("profile")
    )
    remake_profile = None
    if isinstance(raw_profile, str) and raw_profile.strip():
        try:
            remake_profile = normalize_historical_profile(raw_profile)
        except ValueError:
            # Preserve unknown custom remake_profile if explicitly named remake_profile; ignore unrelated profile keys.
            if job.get("remake_profile") or meta.get("remake_profile"):
                remake_profile = _component(raw_profile.strip())
    raw_aspect = job.get("aspect_ratio") or meta.get("aspect_ratio")
    if isinstance(raw_aspect, str):
        raw_aspect = raw_aspect.strip() or None
    aspect_ratio = raw_aspect
    if remake_profile in VALID_HISTORICAL_PROFILES:
        try:
            aspect_ratio = resolve_historical_profile(
                remake_profile, target_aspect_ratio=raw_aspect
            ).target_aspect_ratio
        except ValueError as exc:
            raise InvalidPackage("CONFLICTING_ASPECT_RATIO", str(exc)) from None
    elif raw_aspect is not None:
        normalized_ar = infer_aspect_for_profile(None, raw_aspect)
        aspect_ratio = normalized_ar or raw_aspect
    return remake_profile, aspect_ratio


def _normalize_job(job, jobs_file, root, boundary, paths, *, meta=None):
    uid = _unit(job)
    if job.get("unit_id", uid) != uid:
        raise InvalidPackage("CONFLICTING_UNIT_ID")
    batch = jobs_file.parent
    bases = [batch, root, boundary]
    if boundary == paths.project_dir.resolve():
        bases.extend((paths.work_dir, paths.project_dir))
    missing = []
    # A package can describe production inputs, never audit receipts, worker state or account credentials.
    fields = {*PROMPTS, *REF_FIELDS, *REF_LISTS, "aspect_ratio", "remake_profile", "profile", "unit", "unit_id", "stage",
              "segment_id", "segment", "shot_id", "shot", "frame_type", "frame_id", "wave",
              "visible_characters", "exact_people_count", "people_count", "character", "role_id",
              "scene", "scene_name", "scene_id", "canonical_scene", "ref_roles", "visual_spec",
              "target_path", "formal_path", "output_path", "need_tail_frame", "character_subtype",
              "multi_character_order", "attempt", "prompt_file", "prompt_path", "output_dir",
              "depends_on", "parent_shot_id", "chain_from_prev", "reuse_prev_end",
              "reuse_source_unit_id", "reuse_source_path", "camera_anchor_unit_id",
              "camera_anchor_path", "lock_end_frame"}
    normalized = {k: v for k, v in job.items() if k in fields}
    normalized.update(unit=uid, unit_id=uid)
    remake_profile, aspect_ratio = _resolve_profile_and_aspect(job, meta=meta)
    if remake_profile:
        normalized["remake_profile"] = remake_profile
    if aspect_ratio:
        normalized["aspect_ratio"] = aspect_ratio
    if "profile" in normalized and normalized["profile"] != remake_profile:
        normalized.pop("profile", None)
    for key in ("character", "role_id", "canonical_scene", "segment_id", "shot_id", "frame_type",
                "parent_shot_id", "reuse_source_unit_id", "camera_anchor_unit_id"):
        if normalized.get(key):
            _component(str(normalized[key]))
    for key in ("reuse_source_path", "camera_anchor_path"):
        if job.get(key):
            if not isinstance(job[key], str):
                raise InvalidPackage("INVALID_OUTPUT", key)
            target = _under(paths.project_dir / job[key], paths.delivery_dir)
            if target.suffix.lower() != ".png":
                raise InvalidPackage("INVALID_OUTPUT", key)
    characters = normalized.get("visible_characters", [])
    if not isinstance(characters, list):
        raise InvalidPackage("INVALID_CHARACTER_LIST", uid)
    for name in characters:
        _component(name)
    if job.get("output_dir"):
        if not isinstance(job["output_dir"], str):
            raise InvalidPackage("INVALID_OUTPUT_DIR", uid)
        if ".." in job["output_dir"].replace("\\", "/").split("/"):
            raise InvalidPackage("INVALID_OUTPUT_DIR", uid)
        _under(batch / job["output_dir"], boundary)
    for key in (*REF_LISTS, *REF_FIELDS):
        raw = job.get(key)
        if raw is None or raw == "":
            continue
        items = raw if isinstance(raw, list) else [raw]
        if key in REF_FIELDS and len(items) != 1:
            raise InvalidPackage("INVALID_REFERENCE", key)
        refs = []
        for item in items:
            if isinstance(item, dict):
                item = next((item[k] for k in ("path", "file", "image", "src", "uri") if item.get(k)), None)
            try:
                refs.append(str(_asset(item, bases, boundary, IMAGE_SUFFIXES, paths)))
            except InvalidPackage as exc:
                if not exc.missing:
                    raise
                missing.extend(exc.missing)
        normalized[key] = refs if key in REF_LISTS else next(iter(refs), None)
    if missing:
        raise InvalidPackage("MISSING_ASSETS", missing=missing)
    for key in ("target_path", "formal_path", "output_path"):
        if job.get(key):
            if not isinstance(job[key], str):
                raise InvalidPackage("INVALID_OUTPUT", key)
            target = _under(paths.project_dir / job[key], paths.delivery_dir)
            if target.suffix.lower() != ".png":
                raise InvalidPackage("INVALID_OUTPUT", key)
    prompt_file = job.get("prompt_file") or job.get("prompt_path")
    if prompt_file:
        prompt_path = _asset(prompt_file, bases, boundary, {".txt"}, paths)
    else:
        prompt_path = _under(batch / uid / "完整提示词.txt", boundary)
    if prompt_path.is_file():
        if prompt_path.stat().st_size > 1024**2:
            raise InvalidPackage("PROMPT_TOO_LARGE", uid)
        prompt = prompt_path.read_text(encoding="utf-8-sig")
    else:
        prompt = next((job[k] for k in PROMPTS if isinstance(job.get(k), str) and job[k].strip()), "")
    if not prompt.strip():
        raise InvalidPackage("MISSING_PROMPT", missing=[f"{uid}/完整提示词.txt"])
    return normalized, prompt


def _assignments(value, known, paths):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise InvalidPackage("INVALID_ASSIGNMENTS")
    result = {}
    assigned = set()
    for profile, groups in value.items():
        _component(profile)
        if not isinstance(groups, list):
            raise InvalidPackage("INVALID_ASSIGNMENTS", profile)
        result[profile] = []
        for group in groups:
            if not isinstance(group, dict) or set(group) - {"project_id", "work_dir", "units"}:
                raise InvalidPackage("INVALID_ASSIGNMENT_GROUP")
            units = group.get("units")
            if not isinstance(units, list) or not units:
                raise InvalidPackage("INVALID_ASSIGNMENT_UNITS")
            copy = {"units": []}
            for uid in units:
                if _component(uid) not in known or uid in assigned:
                    raise InvalidPackage("UNKNOWN_OR_DUPLICATE_ASSIGNED_UNIT", uid)
                assigned.add(uid)
                copy["units"].append(uid)
            if group.get("project_id"):
                copy["project_id"] = _component(group["project_id"])
            if group.get("work_dir"):
                if not isinstance(group["work_dir"], str):
                    raise InvalidPackage("INVALID_ASSIGNMENT_WORK_DIR")
                copy["work_dir"] = str(_episode_scope(paths.project_dir / group["work_dir"], paths))
            result[profile].append(copy)
    return result


def _waves(value):
    if value is None or value == "":
        return None
    values = value if isinstance(value, (tuple, list, set)) else [value]
    try:
        waves = {int(x) for x in values}
    except (ValueError, TypeError):
        raise InvalidPackage("INVALID_WAVE") from None
    if not waves or not waves <= {1, 2, 3, 4}:
        raise InvalidPackage("INVALID_WAVE")
    return waves


def _prepare_p1(manifest_root, boundary, paths, scratch, assignments):
    manifest = _under(manifest_root / "待生图帧清单.json", boundary)
    doc = _json(manifest)
    rows = _rows(doc)
    # Validate all input paths and filenames before letting plan-batches materialize a unit.
    prepared = []
    identities = set()
    doc_meta = doc if isinstance(doc, dict) else {}
    for row in rows:
        normalized, prompt = _normalize_job(row, manifest, manifest_root, boundary, paths, meta=doc_meta)
        uid = normalized["unit"]
        if uid.casefold() in identities:
            raise InvalidPackage("DUPLICATE_UNIT", uid)
        identities.add(uid.casefold())
        normalized["prompt"] = prompt
        normalized.pop("prompt_file", None)
        normalized.pop("output_dir", None)
        prepared.append(normalized)
    _assignments(assignments, {j["unit"] for j in prepared}, paths)
    work = _episode_scope(paths.work_dir, paths)
    if manifest_root != work:
        # Plan against the actual episode so its cuts.csv, P1 alignment and prior approvals still apply.
        if next(paths.batches_dir.glob("批次*/jobs.json"), None):
            raise InvalidPackage("P1_DESTINATION_HAS_BATCHES", "目标单集已有批次，请接入已有批次目录")
        asset_root = _under(work / "_p2_pack_refs", work)
        staged_refs = {}

        def install_ref(raw):
            if raw not in staged_refs:
                src = Path(raw)
                digest = sha256_file(src).lower()
                dest = _under(asset_root / digest / src.name, work)
                dest.parent.mkdir(parents=True, exist_ok=True)
                if not dest.exists():
                    temp = scratch / uuid.uuid4().hex
                    shutil.copyfile(src, temp)
                    if sha256_file(temp).lower() != digest:
                        raise InvalidPackage("SOURCE_CHANGED", src.name)
                    os.replace(temp, dest)
                staged_refs[raw] = str(dest)
            return staged_refs[raw]

        for row in prepared:
            for key in REF_LISTS:
                if row.get(key):
                    row[key] = [install_ref(x) for x in row[key]]
            for key in REF_FIELDS:
                if row.get(key):
                    row[key] = install_ref(row[key])
            row.pop("prompt_path", None)
        if isinstance(doc, dict):
            key = next(k for k in ("jobs", "units", "tasks", "items", "frames") if k in doc)
            payload = {k: doc[k] for k in ("schema_version", "episode", "aspect_ratio", "profile", "remake_profile") if k in doc}
            payload[key] = prepared
        else:
            payload = prepared
        destination = _under(work / manifest.name, work)
        if destination.exists() and _json(destination) != payload:
            raise InvalidPackage("P1_MANIFEST_CONFLICT", destination.name)
        write_json_atomic(destination, payload)
    result = subprocess.run([sys.executable, "-B", str(BATCH_OPS), "plan-batches", "--work-dir", str(work)],
                            capture_output=True, check=False)
    if result.returncode:
        from .p2_desk import sanitize_text
        message = sanitize_text(result.stderr.decode("utf-8", errors="replace")[-1600:])
        raise InvalidPackage("PLAN_BATCHES_FAILED", f"plan-batches exit {result.returncode}: {message}")
    batches = sorted((work / "生成批次").glob("批次*/jobs.json"))
    if not batches:
        raise InvalidPackage("NO_PLANNED_BATCHES")
    return work, batches


def _load_units(paths, root, jobs_files, boundary, package_type):
    batches = {}
    all_ids = set()
    missing = []
    for jobs_file in jobs_files:
        _episode_scope(_under(jobs_file, boundary), paths)
        doc = _json(jobs_file)
        meta = doc if isinstance(doc, dict) else {}
        native = jobs_file.parent.parent.resolve() == paths.batches_dir.resolve()
        batch_id = _component(meta.get("batch_id") or jobs_file.parent.name)
        if native and batch_id != jobs_file.parent.name:
            raise InvalidPackage("BATCH_ID_MISMATCH", batch_id)
        if package_type == "standalone_jobs_pack" and not batch_id.startswith("批次"):
            if not meta.get("batch_id"):
                batch_id = sha256_file(jobs_file)[:12]
            batch_id = "批次_" + batch_id
        if batch_id.casefold() in batches or not batch_id.startswith("批次"):
            raise InvalidPackage("INVALID_BATCH_ID", batch_id)
        units = []
        for job in _rows(doc):
            try:
                normalized, prompt = _normalize_job(job, jobs_file, root, boundary, paths, meta=meta)
            except InvalidPackage as exc:
                if not exc.missing:
                    raise
                missing.extend(exc.missing)
                continue
            uid = normalized["unit"]
            if uid.casefold() in all_ids:
                raise InvalidPackage("DUPLICATE_UNIT", uid)
            all_ids.add(uid.casefold())
            wave = _waves(job.get("wave") or meta.get("wave") or 1)
            if len(wave) != 1:
                raise InvalidPackage("INVALID_WAVE", uid)
            normalized["wave"] = next(iter(wave))
            if native:
                actual = jobs_file.parent / uid
                if normalized.get("output_dir") and _under(jobs_file.parent / normalized["output_dir"], actual) != actual.resolve():
                    raise InvalidPackage("INVALID_OUTPUT_DIR", uid)
                if normalized.get("prompt_file"):
                    _under(jobs_file.parent / normalized["prompt_file"], actual)
            units.append((normalized, prompt))
        batches[batch_id.casefold()] = (batch_id, meta, units, native)
    if missing:
        raise InvalidPackage("MISSING_ASSETS", missing=list(dict.fromkeys(missing)))
    return list(batches.values())


def _stage_batches(paths, batches, scratch):
    """Build a self-contained batch tree. Publish directory renames only after all inputs validate."""
    from .common import write_text_atomic

    units = []
    pending = []
    for batch_id, meta, jobs, native in batches:
        final = _under(paths.batches_dir / batch_id, paths.project_dir)
        stage = scratch / "publish" / batch_id
        payload = []
        fingerprints = {}
        for original, prompt in jobs:
            job = dict(original)
            uid = job["unit"]
            unit_dir = _under(final / uid, final)
            prompt_path = unit_dir / "完整提示词.txt"
            if not native:
                def copy_ref(value):
                    src = Path(value)
                    if src not in fingerprints:
                        fingerprints[src] = sha256_file(src).lower() + "_" + src.name
                    name = fingerprints[src]
                    dest = stage / "refs" / name
                    if not dest.exists():
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(src, dest)
                    return str(final / "refs" / name)

                for key in REF_LISTS:
                    if job.get(key):
                        job[key] = [copy_ref(x) for x in job[key]]
                for key in REF_FIELDS:
                    if job.get(key):
                        job[key] = copy_ref(job[key])
                write_text_atomic(stage / uid / "完整提示词.txt", prompt)
                job.pop("prompt_path", None)
                job.update(prompt_file=str(prompt_path), output_dir=str(unit_dir), batch_id=batch_id)
                payload.append(job)
            elif original.get("prompt_file"):
                prompt_path = _under(final / original["prompt_file"], unit_dir)
            elif not prompt_path.exists():
                write_text_atomic(prompt_path, prompt)
            inputs = job.get("image_refs") or job.get("reference_images") or job.get("refs") or []
            first = next((ref for ref in inputs if "净参考" in Path(ref).stem
                          or Path(ref).parent.name == "ref_clean_frames"), None)
            source_ref = first or job.get("source_frame") or job.get("scene_source_frame") or job.get("source_image")
            ordered = [source_ref, *inputs, *(job.get(k) for k in REF_FIELDS)]
            for key in REF_LISTS:
                ordered.extend(job.get(key) or [])
            refs = list(dict.fromkeys(x for x in ordered if x))
            units.append({**job, "unit_id": uid, "batch_id": batch_id,
                          "batch_dir": str(final), "jobs_file": str(final / "jobs.json"),
                          "prompt_path": str(prompt_path), "output_dir": str(unit_dir),
                          "refs": refs, "source_ref": source_ref, "visible_characters": job.get("visible_characters", [])})
        if not native:
            manifest = {k: v for k, v in meta.items() if k in ("wave", "window_id", "aspect_ratio", "remake_profile", "tier", "wave_label")}
            if "remake_profile" not in manifest and meta.get("profile"):
                try:
                    manifest["remake_profile"] = normalize_historical_profile(meta["profile"])
                except ValueError:
                    pass
            if "aspect_ratio" not in manifest and manifest.get("remake_profile") in VALID_HISTORICAL_PROFILES:
                manifest["aspect_ratio"] = infer_aspect_for_profile(manifest["remake_profile"])
            manifest.update(batch_id=batch_id, jobs=payload)
            write_json_atomic(stage / "jobs.json", manifest)
            # Include prompts and assets in the receipt, so an edited package never silently replaces a batch.
            signature = hashlib.sha256()
            for member in sorted(p for p in stage.rglob("*") if p.is_file()):
                signature.update(member.relative_to(stage).as_posix().encode("utf-8"))
                signature.update(bytes.fromhex(sha256_file(member)))
            receipt = {"sha256": signature.hexdigest()}
            write_json_atomic(stage / "p2_ingest_receipt.json", receipt)
            pending.append((stage, final, receipt))
    with _publish_lock, _try_scan_lock(scratch.parent) as owns_publish:
        if not owns_publish:
            raise InvalidPackage("EPISODE_INGEST_BUSY")
        incoming = {u["unit_id"].casefold(): u["batch_id"].casefold() for u in units}
        for existing in paths.batches_dir.glob("批次*/jobs.json"):
            _episode_scope(existing, paths)
            for row in _rows(_json(existing)):
                uid = _unit(row)
                if uid.casefold() in incoming and incoming[uid.casefold()] != existing.parent.name.casefold():
                    raise InvalidPackage("UNIT_ALREADY_IN_OTHER_BATCH", uid)
        for _, final, receipt in pending:
            if final.exists():
                marker = final / "p2_ingest_receipt.json"
                if not marker.is_file() or _json(marker) != receipt:
                    raise InvalidPackage("BATCH_ALREADY_EXISTS", final.name)
        for stage, final, receipt in pending:
            if not final.exists():
                final.parent.mkdir(parents=True, exist_ok=True)
                try:
                    stage.rename(final)
                except OSError:
                    marker = final / "p2_ingest_receipt.json"
                    if not marker.is_file() or _json(marker) != receipt:
                        raise
    return units


def inspect_and_ingest_package(target_ep_paths: EpisodePaths, *, source_path=None, zip_bytes=None,
                               zip_filename=None, account_assignments=None, wave_filter=None):
    """Return an admission record; callers enqueue only when ok is true."""
    paths = target_ep_paths
    kind = None
    try:
        if source_path is not None and not isinstance(source_path, (str, Path)):
            raise InvalidPackage("INVALID_SOURCE_PATH")
        if zip_bytes is not None and not isinstance(zip_bytes, (bytes, bytearray)):
            raise InvalidPackage("INVALID_ARCHIVE_BODY")
        if (source_path is None) == (zip_bytes is None):
            raise InvalidPackage("ONE_SOURCE_REQUIRED")
        waves = _waves(wave_filter)
        project = paths.project_dir.resolve()
        source = _episode_scope(paths.project_dir / source_path, paths) if source_path is not None else None
        if source and not source.exists():
            raise InvalidPackage("MISSING_PACKAGE", missing=[str(source)])
        scratch_root = _under(paths.work_dir / "_p2_import_tmp", project)
        scratch_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch_root) as tmp:
            scratch = Path(tmp)
            if zip_bytes is not None or source.is_file():
                name = zip_filename or (source.name if source else "package.zip")
                if Path(_component(name)).suffix.lower() != ".zip":
                    raise InvalidPackage("ZIP_REQUIRED")
                size = len(zip_bytes) if zip_bytes is not None else source.stat().st_size
                if size > MAX_ZIP_BYTES:
                    raise InvalidPackage("ARCHIVE_TOO_LARGE")
                boundary = scratch / "unpacked"
                boundary.mkdir()
                stream = io.BytesIO(zip_bytes) if zip_bytes is not None else source
                _extract(stream, boundary)
                source = boundary
            else:
                boundary = project
            kind, root, manifests = _layout(source, paths)
            if kind == "p1_full_pack":
                with _publish_lock, _try_scan_lock(scratch_root) as owns_plan:
                    if not owns_plan:
                        raise InvalidPackage("P1_PLAN_BUSY")
                    root, manifests = _prepare_p1(root, boundary, paths, scratch, account_assignments)
                # All generated prompts and references reside in the project (scratch is inside work_dir).
                boundary = project
            batches = _load_units(paths, root, manifests, boundary, kind)
            ids = {job["unit"] for _, _, jobs, _ in batches for job, _ in jobs}
            assignments = _assignments(account_assignments, ids, paths)
            units = _stage_batches(paths, batches, scratch)
        ledger = sync_episode_ledger(paths)
        records = ledger["units"]
        if isinstance(records, list):
            records = {r["unit_id"]: r for r in records}
        eligible = [u for u in units if not waves or u["wave"] in waves]
        skipped = [u["unit_id"] for u in eligible if records.get(u["unit_id"], {}).get("status") in {"SAVED", "FINALIZED"}]
        skip_set = set(skipped)
        ready = [u for u in eligible if u["unit_id"] not in skip_set]
        if assignments is not None:
            ready_set = {u["unit_id"] for u in ready}
            assignments = {profile: [{**g, "units": [i for i in g["units"] if i in ready_set]}
                                     for g in groups if ready_set.intersection(g["units"])]
                           for profile, groups in assignments.items()}
        return {"ok": True, "package_type": kind, "units": ready, "skipped": skipped,
                "account_assignments": assignments, "missing": [], "errors": []}
    except (ValueError, OSError, zipfile.BadZipFile, NotImplementedError) as exc:
        from .p2_desk import sanitize_text
        return {"ok": False, "package_type": kind, "units": [], "skipped": [],
                "account_assignments": None, "missing": [sanitize_text(x) for x in getattr(exc, "missing", [])],
                "errors": [{"code": getattr(exc, "code", "INVALID_PACKAGE"), "detail": sanitize_text(str(exc))}]}


@contextmanager
def _try_scan_lock(directory):
    # OS advisory lock is released on process exit, including an unclean desk shutdown.
    lock_path = _under(directory / ".watcher.lock", directory)
    with lock_path.open("a+b") as handle:
        if not handle.tell():
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class InboxWatcher:
    """A stable-file poller. The callback must persist admission before returning success."""

    def __init__(self, paths, enqueue, *, inbox_dir=None, interval_sec=5):
        self.paths = paths
        self.enqueue = enqueue
        self.directory = _episode_scope(inbox_dir or paths.work_dir / "_p2_inbox", paths)
        self.interval_sec = max(0.1, float(interval_sec))
        self._seen = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self.last_error = ""

    def _consume(self, file):
        kwargs = {"source_path": str(file)}
        if file.name.lower().endswith(".jobpack.json"):
            body = _json(file)
            fields = {"source_path", "package_path", "account_assignments", "wave_filter"}
            if not isinstance(body, dict) or set(body) - fields:
                raise InvalidPackage("INVALID_POINTER")
            raw = body.get("source_path") or body.get("package_path")
            if not isinstance(raw, str) or not raw:
                raise InvalidPackage("INVALID_POINTER")
            kwargs["source_path"] = str(_episode_scope(self.paths.project_dir / raw, self.paths))
            if kwargs["source_path"] == str(file):
                raise InvalidPackage("RECURSIVE_POINTER")
            for key in ("account_assignments", "wave_filter"):
                if key in body:
                    kwargs[key] = body[key]
        result = self.enqueue(**kwargs)
        if isinstance(result, tuple):
            result = result[0]
        if isinstance(result, dict) and result.get("ok") is False:
            return False, result.get("errors") or result.get("error") or "INGEST_REJECTED"
        return True, None

    def scan_once(self):
        from .p2_desk import sanitize_text
        self.directory.mkdir(parents=True, exist_ok=True)
        with self._lock, _try_scan_lock(self.directory) as owns_inbox:
            if not owns_inbox:
                return []
            processed = []
            current = {}
            for file in sorted(self.directory.iterdir()):
                if not file.name.lower().endswith((".zip", ".jobpack.json")) or not file.is_file():
                    continue
                try:
                    _under(file, self.directory)
                    info = file.stat()
                except FileNotFoundError:
                    continue
                except InvalidPackage:
                    self.last_error = "OUTSIDE_INBOX"
                    continue
                signature = (info.st_size, info.st_mtime_ns)
                current[file] = signature
                if self._seen.get(file) != signature:
                    continue
                try:
                    ok, detail = self._consume(file)
                except (ValueError, OSError, RuntimeError) as exc:
                    ok, detail = False, sanitize_text(str(exc))
                destination = _under(self.directory / ("processed" if ok else "rejected"), self.directory)
                destination.mkdir(exist_ok=True)
                target = destination / file.name
                if target.exists():
                    target = destination / f"{uuid.uuid4().hex}_{file.name}"
                file.rename(target)
                if detail is not None:
                    write_json_atomic(destination / (target.name + ".error.json"),
                                      {"error": sanitize_text(str(detail))[:2000]})
                current.pop(file)
                processed.append({"ok": ok, "file": target.name})
            self._seen = current
            return processed

    def _run(self):
        from .p2_desk import sanitize_text
        while not self._stop.is_set():
            try:
                self.scan_once()
                self.last_error = ""
            except Exception as exc:
                # Polling failures remain observable even when the filesystem is temporarily offline.
                self.last_error = sanitize_text(str(exc))
            self._stop.wait(self.interval_sec)

    def start(self):
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self._thread = threading.Thread(target=self._run, name="P2-inbox", daemon=True)
                self._thread.start()

    def stop(self):
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()
