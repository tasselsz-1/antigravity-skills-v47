"""`tools.flow_video_adapter` 命令行入口（inspect / split-plan / stage-runner / concat / extract-qc）。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .anime_s3_adapter import load_anime_episode, recommend_split_plan, stage_flow_runner_workspace
from .concat_and_qc import concat_hard_cut_clips, extract_qc_contact_sheet


def _parse_kv_splits(items: list[str] | None) -> dict[str, int]:
    out: dict[str, int] = {}
    for raw in items or []:
        if "=" not in raw:
            raise ValueError(f"--split 参数必须为 SXX=0|2|3 格式，收到: {raw}")
        k, v = raw.split("=", 1)
        out[k.strip()] = int(v.strip())
    return out


def _parse_kv_paths(items: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in items or []:
        if "=" not in raw:
            raise ValueError(f"--prompt 参数必须为 PART_ID=PATH 格式，收到: {raw}")
        k, v = raw.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -B -m tools.flow_video_adapter",
        description="Google Flow Omni 1.2 Flash 解耦适配 CLI（承接动漫 S3 / 独立项目 → flow_runner 标准契约）",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_ins = sub.add_parser("inspect", help="只读巡检动漫 S3 集目录的提示词、参考图与格式卡 V1.2 风险")
    p_ins.add_argument("--episode-dir", required=True)
    p_ins.add_argument("--series-root", default=None)
    p_ins.add_argument("--segments", default=None, help="逗号分隔，如 S01,S02")

    p_sp = sub.add_parser("split-plan", help="按格式卡 V1.2 生成 <=10s 物理硬切方案与积分节省明细")
    p_sp.add_argument("--episode-dir", required=True)
    p_sp.add_argument("--series-root", default=None)
    p_sp.add_argument("--segments", default=None)
    p_sp.add_argument("--split", action="append", help="覆盖切点，如 --split S01=3 --split S05=2")

    p_st = sub.add_parser("stage-runner", help="物化 flow_runner.py 可直跑的解耦工作区（0 积分，不改源目录）")
    p_st.add_argument("--episode-dir", required=True)
    p_st.add_argument("--series-root", default=None)
    p_st.add_argument("--out-ws", required=True)
    p_st.add_argument("--segments", default=None)
    p_st.add_argument("--split", action="append", help="覆盖切点，如 --split S01=3")
    p_st.add_argument("--prompt", action="append", help="指定精修英文提示词文件，如 --prompt S01_PartA=path.txt")
    p_st.add_argument("--profile", default="account_2", help="Flow 视频账号（禁止 3 号 account_3）")
    p_st.add_argument("--episode-label", default=None)

    p_cc = sub.add_parser("concat", help="物理硬切拼接多段 Flow Omni MP4")
    p_cc.add_argument("--inputs", nargs="+", required=True)
    p_cc.add_argument("--output", required=True)
    p_cc.add_argument("--fps", type=int, default=24)

    p_qc = sub.add_parser("extract-qc", help="提取抽帧接触表 JPG（供独立 flash 子代理质检）")
    p_qc.add_argument("--video", required=True)
    p_qc.add_argument("--output", required=True)
    p_qc.add_argument("--timestamps", default=None, help="逗号分隔秒数，如 0.8,2.2,3.6,5.0,7.5,9.5")
    p_qc.add_argument("--cols", type=int, default=3)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "inspect":
        bundle = load_anime_episode(args.episode_dir, series_root=args.series_root)
        segs = (
            [bundle.get_segment(s.strip()) for s in args.segments.split(",") if s.strip()]
            if args.segments
            else bundle.segments
        )
        payload = {
            "episode_id": bundle.episode_id,
            "title": bundle.title,
            "aspect_ratio": bundle.aspect_ratio,
            "segment_count": len(segs),
            "segments": [
                {
                    "segment_id": s.segment_id,
                    "title": s.title,
                    "format_kind": s.format_kind,
                    "duration_sec": s.duration_sec,
                    "shot_count": len(s.shots),
                    "color_ref_count": len(s.color_refs),
                    "storyboard_stripped": bool(s.storyboard_path),
                    "warnings": s.warnings,
                }
                for s in segs
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "split-plan":
        bundle = load_anime_episode(args.episode_dir, series_root=args.series_root)
        segs = (
            [bundle.get_segment(s.strip()) for s in args.segments.split(",") if s.strip()]
            if args.segments
            else bundle.segments
        )
        overrides = _parse_kv_splits(args.split)
        plans = [recommend_split_plan(s, split_after_shot=overrides.get(s.segment_id)).to_dict() for s in segs]
        print(json.dumps({"episode_id": bundle.episode_id, "plans": plans}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "stage-runner":
        seg_ids = [s.strip() for s in args.segments.split(",") if s.strip()] if args.segments else None
        job = stage_flow_runner_workspace(
            args.episode_dir,
            output_workspace=args.out_ws,
            segment_ids=seg_ids,
            split_overrides=_parse_kv_splits(args.split),
            prompt_files=_parse_kv_paths(args.prompt),
            flow_profile=args.profile,
            series_root=Path(args.series_root) if args.series_root else None,
            episode_label=args.episode_label,
        )
        print(json.dumps(job, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "concat":
        meta = concat_hard_cut_clips(args.inputs, args.output, fps=args.fps)
        print(json.dumps(meta, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "extract-qc":
        ts = [float(x.strip()) for x in args.timestamps.split(",") if x.strip()] if args.timestamps else None
        out = extract_qc_contact_sheet(args.video, args.output, timestamps=ts, cols=args.cols)
        print(json.dumps({"contact_sheet": str(out)}, ensure_ascii=False, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
