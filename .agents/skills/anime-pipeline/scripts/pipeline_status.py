# -*- coding: utf-8 -*-
"""AI 动漫六步模块化流水线状态体检器（只读）。

用法：
  python pipeline_status.py "<项目根目录或SERIES目录>" [--episode ep01]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8")


def resolve_roots(raw_dir: str) -> tuple[Path | None, Path]:
    p = Path(raw_dir).expanduser().resolve()
    if (p / "series.json").is_file():
        parent = p.parent
        script_root = parent if (parent / "00_项目策划与设定总纲.md").is_file() else None
        return script_root, p
    anim = p / "动画制作"
    if anim.is_dir() or (p / "00_项目策划与设定总纲.md").is_file():
        return p, anim
    return None, p


def count_glob(folder: Path, pattern: str) -> int:
    return len(list(folder.glob(pattern))) if folder.is_dir() else 0


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def check_step5_receipt(series_dir: Path, ep_dir: Path, manifest_path: Path) -> dict:
    receipt_path = ep_dir / "h3_jobs" / "upload_receipt.json"
    if not receipt_path.is_file():
        return {"done": False, "receipt": False, "stale": False, "drive_path": None, "reason": "尚未上传到 Google Drive"}
    try:
        rec = json.loads(receipt_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"done": False, "receipt": True, "stale": True, "drive_path": None, "reason": f"upload_receipt.json 解析失败: {exc}"}

    drive_path = rec.get("drive_full_path") or rec.get("drive_series_dir")
    if rec.get("status") != "ok":
        return {"done": False, "receipt": True, "stale": True, "drive_path": drive_path, "reason": f"上传回执状态异常: {rec.get('status')}"}
    if not manifest_path.is_file():
        return {"done": False, "receipt": True, "stale": True, "drive_path": drive_path, "reason": "本地缺少 manifest.json"}

    cur_manifest_sha = sha256_file(manifest_path)
    if rec.get("manifest_sha256") != cur_manifest_sha:
        return {"done": False, "receipt": True, "stale": True, "drive_path": drive_path, "reason": "manifest.json 在上传后已修改，需重新执行第五步上传"}

    # 同步核验已记录文件的大小与 SHA256，防止原地覆盖参考图/故事板后误以为云端仍最新
    for item in rec.get("verified_files") or []:
        rel = item.get("rel_path")
        if not rel:
            continue
        p = series_dir / rel
        if not p.is_file() or p.stat().st_size != item.get("local_size"):
            return {"done": False, "receipt": True, "stale": True, "drive_path": drive_path, "reason": f"本地素材已变动: {rel}"}
        if item.get("sha256") and sha256_file(p) != item["sha256"]:
            return {"done": False, "receipt": True, "stale": True, "drive_path": drive_path, "reason": f"本地素材内容已更新: {rel}"}

    return {
        "done": True,
        "receipt": True,
        "stale": False,
        "drive_path": drive_path,
        "uploaded_at": rec.get("uploaded_at"),
        "verified_files_count": rec.get("verified_files_count", 0),
        "reason": "已上传并校验通过",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="检查动漫六步流水线当前进度并推荐下一步 Skill")
    parser.add_argument("project_dir", help="剧本总根目录或 SERIES（动画制作）目录")
    parser.add_argument("--episode", default="ep01", help="待检查集号（默认 ep01）")
    parser.add_argument("--json", action="store_true", help="输出纯 JSON")
    args = parser.parse_args()

    script_root, series_dir = resolve_roots(args.project_dir)
    ep = args.episode
    ep_dir = series_dir / ep

    # Step 1 检查
    has_bible = bool(script_root and (script_root / "00_项目策划与设定总纲.md").is_file())
    master_files = list(script_root.glob("完整合集*总稿*.md")) if script_root else []
    s1_done = has_bible and bool(master_files)

    # Step 2 检查
    series_json = series_dir / "series.json"
    s2_chars, s2_scenes, s2_missing_refs = 0, 0, []
    if series_json.is_file():
        try:
            s_data = json.loads(series_json.read_text(encoding="utf-8"))
            chars = s_data.get("characters") or []
            scenes = s_data.get("scenes") or []
            s2_chars, s2_scenes = len(chars), len(scenes)
            for item in [*chars, *(s_data.get("groups") or []), *scenes]:
                ref = (item.get("ref") or "").strip()
                if ref and not (series_dir / ref).is_file():
                    s2_missing_refs.append(ref)
        except Exception as exc:
            s2_missing_refs.append(f"series.json 解析失败: {exc}")
    s2_done = series_json.is_file() and s2_chars > 0 and not s2_missing_refs

    # Step 3 检查
    ep_json = ep_dir / "episode.json"
    sb_count = count_glob(ep_dir / "storyboards", "故事板*.png") + (1 if (ep_dir / "故事板.png").is_file() else 0)
    jm_prompts = count_glob(ep_dir / "prompts", "2_视频*.txt")
    has_index = (ep_dir / "即梦画布制作总控索引.md").is_file()
    s3_done = ep_json.is_file() and sb_count > 0 and jm_prompts > 0 and has_index

    # Step 4 检查
    manifest_path = ep_dir / "h3_jobs" / "manifest.json"
    h3_jobs_count, h3_missing = 0, []
    if manifest_path.is_file():
        try:
            m_data = json.loads(manifest_path.read_text(encoding="utf-8"))
            jobs = m_data.get("jobs") or []
            h3_jobs_count = len(jobs)
            for j in jobs:
                h3_missing.extend(j.get("missing_files") or [])
        except Exception as exc:
            h3_missing.append(f"manifest.json 解析失败: {exc}")
    s4_done = manifest_path.is_file() and h3_jobs_count > 0 and not h3_missing

    # Step 5 检查（Google Drive 网盘上传与指纹有效性）
    s5_info = check_step5_receipt(series_dir, ep_dir, manifest_path)
    s5_done = s4_done and bool(s5_info["done"])

    # Step 6, Branch 2 & Branch 3 (Flow Omni) 检查
    clips_dir = ep_dir / "clips"
    h3_clips = count_glob(clips_dir, "*_h3.mp4")
    all_clips = count_glob(clips_dir, "*.mp4")
    review_imgs = count_glob(ep_dir / "review", "*_帧.jpg")
    flow_ws_dir = ep_dir / "flow_ws"
    flow_job_json = flow_ws_dir / "flow_video_job.json"
    flow_sealed = count_glob(flow_ws_dir, "*_SEALED_MANIFEST.json")
    s6_done = h3_clips > 0 and review_imgs > 0
    b2_done = (all_clips - h3_clips) > 0 and review_imgs > 0
    b3_done = flow_sealed > 0

    if not s1_done and not s2_done:
        next_skill = "anime-s1-script"
        reason = "尚未发现总纲/剧本总稿与 series.json，建议从第一步「原视频生剧本」起步。"
    elif not s2_done:
        next_skill = "anime-s2-character"
        reason = "剧本已就绪但 series.json 或 refs/ 角色场景资产未齐备，建议进入第二步「单集增量角色生成」。"
    elif not s3_done:
        next_skill = "anime-s3-storyboard-jimeng"
        reason = f"{ep} 尚未完成故事板与即梦 18 槽位提示词封板，建议进入第三步「剧本生分镜板和即梦提示词」。"
    elif not s4_done and not b2_done and not b3_done:
        next_skill = "anime-s4-jimeng-to-h3 或 anime-b2-jimeng-video 或 anime-b3-flow-video"
        reason = (
            f"{ep} 第三步已封板！进入三分叉：走 H3+网盘+Colab 请触发第四步 anime-s4-jimeng-to-h3；"
            f"走即梦画布请触发分叉点2 anime-b2-jimeng-video；走 Google Flow Omni 分段出片请触发分叉点3 anime-b3-flow-video。"
        )
    elif s4_done and not s5_done and not s6_done:
        next_skill = "anime-s5-drive-upload"
        reason = (
            f"{ep} 的 H3 任务单已变更（{s5_info['reason']}），请先重跑第五步「网盘上传到 Google Drive」。"
            if s5_info.get("stale")
            else f"{ep} 的 H3 任务清单 manifest.json（{h3_jobs_count} 段）已校验封包，请进入第五步「网盘上传到 Google Drive」。"
        )
    elif s5_done and not s6_done:
        next_skill = "anime-s6-colab-video"
        reason = f"{ep} 已完成网盘上传与远端核验（{s5_info['drive_path']}），可直接进入第六步「Colab 生视频」。"
    else:
        next_skill = "anime-b2-jimeng-video 或 anime-s6-colab-video（收尾拼接/开下一集）"
        reason = f"{ep} 已有成片与抽帧记录（共 {all_clips} 条 mp4，其中 H3={h3_clips}），可验收拼接或进入下一集增量建库。"

    report = {
        "script_root": str(script_root) if script_root else None,
        "series_dir": str(series_dir),
        "episode": ep,
        "steps": {
            "s1_script": {"done": s1_done, "bible": has_bible, "master_count": len(master_files)},
            "s2_character": {"done": s2_done, "characters": s2_chars, "scenes": s2_scenes, "missing_refs": s2_missing_refs},
            "s3_storyboard_jimeng": {"done": s3_done, "episode_json": ep_json.is_file(), "storyboards": sb_count, "jimeng_prompts": jm_prompts, "index": has_index},
            "s4_jimeng_to_h3": {"done": s4_done, "manifest": manifest_path.is_file(), "jobs": h3_jobs_count, "missing_files": h3_missing},
            "s5_drive_upload": s5_info,
            "s6_colab_video": {"done": s6_done, "h3_clips": h3_clips, "review_sheets": review_imgs},
            "b2_jimeng_video": {"done": b2_done, "non_h3_clips": max(0, all_clips - h3_clips), "review_sheets": review_imgs},
            "b3_flow_video": {"done": b3_done, "job_staged": flow_job_json.is_file(), "sealed_manifests": flow_sealed},
        },
        "recommended_next": next_skill,
        "reason": reason,
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    mark = lambda ok: "✅" if ok else "⬜"
    print(f"=== AI 动漫六步流水线状态体检（{ep}）===")
    print(f"剧本根目录: {script_root or '（独立动画工程，未绑定上级剧本目录）'}")
    print(f"系列目录  : {series_dir}")
    print(f"  {mark(s1_done)} Step 1 [anime-s1-script]            总纲={has_bible}, 总稿数={len(master_files)}")
    print(f"  {mark(s2_done)} Step 2 [anime-s2-character]         角色={s2_chars}, 场景={s2_scenes}, 缺图={len(s2_missing_refs)}")
    print(f"  {mark(s3_done)} Step 3 [anime-s3-storyboard-jimeng] episode.json={ep_json.is_file()}, 故事板={sb_count}, 即梦词={jm_prompts}, 索引={has_index}")
    print(f"  {mark(s4_done)} Step 4 [anime-s4-jimeng-to-h3]      manifest={manifest_path.is_file()}, 任务段数={h3_jobs_count}, 缺料={len(h3_missing)}")
    print(f"  {mark(s5_done)} Step 5 [anime-s5-drive-upload]      回执={s5_info['receipt']}, 有效={s5_done}, 云端={s5_info.get('drive_path') or '未上传'}")
    print(f"  {mark(s6_done)} Step 6 [anime-s6-colab-video]       H3成片={h3_clips}, 抽帧拼图={review_imgs}")
    print(f"  {mark(b2_done)} 分叉2  [anime-b2-jimeng-video]      非H3成片={max(0, all_clips - h3_clips)}, 抽帧拼图={review_imgs}")
    print(f"  {mark(b3_done)} 分叉3  [anime-b3-flow-video]        flow任务单={flow_job_json.is_file()}, 封板清单={flow_sealed}")
    if s2_missing_refs:
        print(f"  ⚠️ Step 2 缺失参考文件: {s2_missing_refs}")
    if h3_missing:
        print(f"  ⚠️ Step 4 任务缺料: {h3_missing}")
    if s5_info.get("stale"):
        print(f"  ⚠️ Step 5 上传回执已过期: {s5_info['reason']}")
    print(f"\n👉 下一步推荐: {next_skill}")
    print(f"   说明: {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
