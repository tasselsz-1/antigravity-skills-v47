"""voice-dubbing-studio 统一 CLI 入口（python -B -m tools.dubbing_studio <subcmd>）。"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .adapters.remake_v4_adapter import load_remake_v4_profile
from .adapters.standalone_adapter import load_standalone_profile
from .adapters.translate_adapter import load_translate_profile
from .cast.timbre_lock import audit_single_voice_lock
from .core.constants import (
    DEFAULT_COMPUTE_BACKEND,
    EXPLICIT_LOCAL_GPU_MODEL_WHITELIST,
    FLOW_NATIVE_AV_LAG_SEC,
    LOCKED_TIME_STRETCH_RATIO,
    TARGET_SAMPLE_RATE,
)
from .core.project_profile import ProjectProfile
from .synth.compute_guard import build_colab_release_wrapper
from .synth.engine_router import ENGINE_CATALOG, build_shot_group_synth_plan, build_synth_plan


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for k, v in payload.items():
            print(f"{k}: {v}")


def cmd_doctor(args: argparse.Namespace) -> int:
    deps = {}
    for mod in ("numpy", "scipy", "soundfile", "yaml"):
        try:
            __import__(mod)
            deps[mod] = True
        except Exception:
            deps[mod] = False
    payload = {
        "ok": all(deps.values()),
        "version": __version__,
        "adr_policy": "ADR-0011",
        "default_compute_backend": DEFAULT_COMPUTE_BACKEND,
        "explicit_local_gpu_whitelist": sorted(EXPLICIT_LOCAL_GPU_MODEL_WHITELIST),
        "locked_time_stretch_ratio": LOCKED_TIME_STRETCH_RATIO,
        "target_sample_rate_hz": TARGET_SAMPLE_RATE,
        "flow_native_av_lag_sec": FLOW_NATIVE_AV_LAG_SEC,
        "ffmpeg_available": bool(shutil.which("ffmpeg")),
        "python_deps": deps,
        "engines": sorted(ENGINE_CATALOG.keys()),
    }
    _emit(payload, args.json)
    return 0 if payload["ok"] else 2


def cmd_init(args: argparse.Namespace) -> int:
    if args.mode == "standalone":
        prof = load_standalone_profile(
            project_id=args.project_id,
            episode_id=args.episode_id,
            lines_source=args.lines_source,
            output_dir=args.output_dir,
            voice_cast_dir=args.voice_cast_dir or "",
            clean_clips_dir=args.clean_clips_dir or "",
            compute_backend=args.compute,
            explicit_local_gpu_approved=args.approve_local_gpu,
        )
    elif args.mode == "remake_v4":
        prof = load_remake_v4_profile(
            project_root=args.project_root,
            episode=args.episode_id,
            output_dir=args.output_dir or "",
            compute_backend=args.compute,
            explicit_local_gpu_approved=args.approve_local_gpu,
        )
    else:
        prof = load_translate_profile(
            dub_segments_json=args.dub_segments,
            project_id=args.project_id or "",
            episode_id=args.episode_id,
            source_video_mp4=args.source_video or "",
            output_dir=args.output_dir or "",
            compute_backend=args.compute,
            explicit_local_gpu_approved=args.approve_local_gpu,
        )

    errors = prof.validate()
    saved = ""
    if args.out_profile and not args.dry_run:
        saved = str(prof.save_json(args.out_profile))

    payload = {
        "ok": len(errors) == 0,
        "dry_run": bool(args.dry_run),
        "mode": prof.source_mode,
        "project_id": prof.project_id,
        "episode_id": prof.episode_id,
        "role_count": len(prof.roles),
        "line_count": len(prof.lines),
        "compute_backend": prof.compute_backend,
        "saved_profile": saved,
        "validation_errors": errors,
    }
    _emit(payload, args.json)
    return 0 if payload["ok"] else 2


def cmd_verify(args: argparse.Namespace) -> int:
    prof = ProjectProfile.load_json(args.profile)
    errors = prof.validate()

    rendered: list[dict[str, Any]]
    if args.rendered_json:
        raw = json.loads(Path(args.rendered_json).read_text(encoding="utf-8"))
        rendered = raw if isinstance(raw, list) else (raw.get("lines") or raw.get("records") or [])
    else:
        rendered = [
            {
                "line_id": ln.line_id,
                "role": ln.role,
                "engine": prof.roles[ln.role].engine if ln.role in prof.roles else "voxcpm2",
                "master_wav": prof.roles[ln.role].master_wav if ln.role in prof.roles else "",
            }
            for ln in prof.lines
        ]

    lock_report = audit_single_voice_lock(prof, rendered)
    synth_plans = build_synth_plan(prof) if not errors else []
    ok = (len(errors) == 0) and lock_report.passed
    payload = {
        "ok": ok,
        "profile_errors": errors,
        "total_voice_switches": lock_report.total_voice_switches,
        "voice_lock_passed": lock_report.passed,
        "voice_lock_violations": lock_report.violations,
        "planned_synth_lines": len(synth_plans),
        "locked_time_stretch_ratio": prof.locked_time_stretch_ratio,
        "compute_backend": prof.compute_backend,
    }
    _emit(payload, args.json)
    return 0 if ok else 2


def cmd_plan_synth(args: argparse.Namespace) -> int:
    prof = ProjectProfile.load_json(args.profile)
    errors = prof.validate()
    if errors:
        _emit({"ok": False, "errors": errors}, args.json)
        return 2
    plans = (
        build_shot_group_synth_plan(prof, candidates_per_line=args.candidates)
        if getattr(args, "shot_groups", False)
        else build_synth_plan(prof, candidates_per_line=args.candidates)
    )
    need_colab = any(p.compute.requires_colab_release for p in plans)
    payload = {
        "ok": True,
        "shot_group_mode": bool(getattr(args, "shot_groups", False)),
        "planned_lines": len(plans),
        "requires_colab_release": need_colab,
        "colab_wrapper_preview": build_colab_release_wrapper("python run_colab_dubbing.py") if need_colab else "",
        "sample_jobs": [
            {
                "line_id": p.line_id,
                "role": p.role,
                "engine": p.engine,
                "backend": p.compute.backend,
                "gpu_tier": p.compute.gpu_tier,
                "target_duration_sec": p.target_duration_sec,
                "stretch_ratio": p.stretch_ratio,
                "is_shot_group_merged": p.is_shot_group_merged,
                "member_line_ids": p.member_line_ids,
                "prefix_continuation_from_job": p.prefix_continuation_from_job,
            }
            for p in plans[:10]
        ],
    }
    _emit(payload, args.json)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dubbing_studio", description="跨项目影视级零拉伸配音引擎 CLI (ADR-0011)")
    p.add_argument("--json", action="store_true", help="输出结构化 JSON")
    sub = p.add_subparsers(dest="command", required=True)

    sp_doc = sub.add_parser("doctor", help="环境依赖与 ADR-0011 红线自检")
    sp_doc.set_defaults(func=cmd_doctor)

    sp_init = sub.add_parser("init", help="通过三大适配器初始化 dubbing_project.json")
    sp_init.add_argument("--mode", choices=["standalone", "remake_v4", "translate"], required=True)
    sp_init.add_argument("--project-id", default="project")
    sp_init.add_argument("--episode-id", default="ep01")
    sp_init.add_argument("--lines-source", default="")
    sp_init.add_argument("--project-root", default="")
    sp_init.add_argument("--dub-segments", default="")
    sp_init.add_argument("--source-video", default="")
    sp_init.add_argument("--voice-cast-dir", default="")
    sp_init.add_argument("--clean-clips-dir", default="")
    sp_init.add_argument("--output-dir", default="")
    sp_init.add_argument("--out-profile", default="")
    sp_init.add_argument("--compute", choices=["colab", "local-gpu"], default=DEFAULT_COMPUTE_BACKEND)
    sp_init.add_argument("--approve-local-gpu", action="store_true", help="显式用户授权使用本机 GPU 白名单模型 (VoxCPM 2)")
    sp_init.add_argument("--dry-run", action="store_true")
    sp_init.set_defaults(func=cmd_init)

    sp_ver = sub.add_parser("verify", help="校验项目配置、单角色 0 切换与 ADR-0011 算力红线")
    sp_ver.add_argument("--profile", required=True)
    sp_ver.add_argument("--rendered-json", default="")
    sp_ver.set_defaults(func=cmd_verify)

    sp_plan = sub.add_parser("plan-synth", help="生成 1.0x 多引擎合成抽卡计划与 Colab 释卡模板")
    sp_plan.add_argument("--profile", required=True)
    sp_plan.add_argument("--candidates", type=int, default=4)
    sp_plan.add_argument("--shot-groups", action="store_true", help="启用解法 1 同镜连句合并与超 12s 前缀续写规划")
    sp_plan.set_defaults(func=cmd_plan_synth)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
