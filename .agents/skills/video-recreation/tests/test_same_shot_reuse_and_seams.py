#!/usr/bin/env python3
"""回归单测：batch_ops.py 同镜同场星形锚点（Hop=1）、reuse_prev_end 零成本跳批与 organize sha256 接缝强检"""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import batch_ops  # noqa: E402


def _write_png(path: Path, payload: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 写合法小 PNG（纯色区分 payload）
    from PIL import Image

    r = payload[0] % 250
    g = payload[1] % 250 if len(payload) > 1 else 10
    b = payload[2] % 250 if len(payload) > 2 else 20
    img = Image.new("RGB", (64, 64), (r, g, b))
    img.save(path, format="PNG")
    return hashlib.sha256(path.read_bytes()).hexdigest().upper()


def _make_v3_visual_spec(ref_roles: list[str]) -> dict:
    return {
        "ref_roles": ref_roles,
        "camera_and_horizon": "Static locked-off medium two-shot at eye level",
        "spatial_layers": {
            "foreground": "Wooden lattice doorframe edge",
            "midground": "Man and woman standing in dim doorway",
            "background": "Rainy twilight grey plaster wall",
        },
        "lighting_vector": "Cold blue-grey twilight from right window, soft rim light",
        "exact_person_count": 2,
        "subjects_inventory": [
            {
                "identity_or_garment": "Woman in dark qipao",
                "grid_pos": "center-left",
                "torso_angle": "three-quarter right",
                "left_hand": "resting at side",
                "right_hand": "resting at side",
                "gaze_target": "downward solemn",
            },
            {
                "identity_or_garment": "Commander in grey coat",
                "grid_pos": "center-right",
                "torso_angle": "three-quarter left",
                "left_hand": "hanging at right edge",
                "right_hand": "resting on her left shoulder",
                "gaze_target": "at woman",
            },
        ],
    }


class TestSameShotReuseAndSeams(unittest.TestCase):
    def _setup_workspace(self, td: str) -> tuple[Path, Path, Path]:
        proj = Path(td)
        ep = "第04集"
        work_dir = proj / "中间文件" / "在制工作区" / ep
        kf_dir = proj / "分集" / ep / "首尾及关键帧"
        work_dir.mkdir(parents=True, exist_ok=True)
        kf_dir.mkdir(parents=True, exist_ok=True)
        return proj, work_dir, kf_dir

    def test_plan_batches_skips_reuse_prev_end_and_binds_star_anchor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj, work_dir, kf_dir = self._setup_workspace(td)
            src_11_s = work_dir / "source_frames" / "seg11_start_净参考.jpg"
            src_11_e = work_dir / "source_frames" / "seg11_end_净参考.jpg"
            src_12_e = work_dir / "source_frames" / "seg12_end_净参考.jpg"
            scene_master = proj / "场景参考" / "场景04_酒楼窗门_母图.png"
            char_comp = work_dir / "角色合集缓存" / "合集_角色A_角色B_主体.png"
            for idx, p in enumerate((src_11_s, src_11_e, src_12_e, scene_master, char_comp), start=1):
                _write_png(p, bytes([idx * 30, idx * 20, idx * 10]))

            anchor_rel = "分集/第04集/首尾及关键帧/segment_11_镜头01_首帧.png"
            seg11_tail_rel = "分集/第04集/首尾及关键帧/segment_11_镜头01_尾帧.png"
            seg12_start_rel = "分集/第04集/首尾及关键帧/segment_12_镜头01_首帧.png"
            seg12_tail_rel = "分集/第04集/首尾及关键帧/segment_12_镜头01_尾帧.png"

            manifest = {
                "schema_version": "3.0",
                "units": [
                    {
                        "unit": "segment_11_镜头01_首帧",
                        "segment": "segment_11",
                        "shot": "镜头01",
                        "frame_type": "首帧",
                        "wave": 3,
                        "parent_shot_id": "shot_06",
                        "target_path": anchor_rel,
                        "source_frame": str(src_11_s.relative_to(proj)).replace("\\", "/"),
                        "scene_ref": "场景参考/场景04_酒楼窗门_母图.png",
                        "exact_person_count": 2,
                        "refs": [
                            str(src_11_s.relative_to(proj)).replace("\\", "/"),
                            "场景参考/场景04_酒楼窗门_母图.png",
                            str(char_comp.relative_to(proj)).replace("\\", "/"),
                        ],
                        "image_prompt": "Static medium two-shot matching Image 1 layout, Image 2 doorway scene, and Image 3 outfits.",
                        "visual_spec": _make_v3_visual_spec(["clean_source", "scene_master", "character_composite"]),
                    },
                    {
                        "unit": "segment_11_镜头01_尾帧",
                        "segment": "segment_11",
                        "shot": "镜头01",
                        "frame_type": "尾帧",
                        "need_tail_frame": True,
                        "tail_reason": "同镜长镜头接力尾帧",
                        "wave": 4,
                        "parent_shot_id": "shot_06",
                        "camera_anchor_unit_id": "segment_11_镜头01_首帧",
                        "camera_anchor_path": anchor_rel,
                        "target_path": seg11_tail_rel,
                        "source_frame": str(src_11_e.relative_to(proj)).replace("\\", "/"),
                        "exact_person_count": 2,
                        "refs": [
                            str(src_11_e.relative_to(proj)).replace("\\", "/"),
                            anchor_rel,
                            str(char_comp.relative_to(proj)).replace("\\", "/"),
                        ],
                        "image_prompt": "Keep identical camera and wall geometry from Image 2 star anchor while advancing posture per Image 1 and Image 3.",
                        "visual_spec": _make_v3_visual_spec(["clean_source", "camera_anchor_star", "character_composite"]),
                    },
                    {
                        "unit": "segment_12_镜头01_首帧",
                        "segment": "segment_12",
                        "shot": "镜头01",
                        "frame_type": "首帧",
                        "wave": 3,
                        "parent_shot_id": "shot_06",
                        "chain_from_prev": True,
                        "reuse_prev_end": True,
                        "reuse_source_unit_id": "segment_11_镜头01_尾帧",
                        "reuse_source_path": seg11_tail_rel,
                        "camera_anchor_unit_id": "segment_11_镜头01_首帧",
                        "camera_anchor_path": anchor_rel,
                        "depends_on": ["segment_11_镜头01_尾帧"],
                        "target_path": seg12_start_rel,
                        "refs": [seg11_tail_rel],
                        "image_prompt": "",
                    },
                    {
                        "unit": "segment_12_镜头01_尾帧",
                        "segment": "segment_12",
                        "shot": "镜头01",
                        "frame_type": "尾帧",
                        "need_tail_frame": True,
                        "tail_reason": "同镜长镜头接力尾帧",
                        "wave": 4,
                        "parent_shot_id": "shot_06",
                        "chain_from_prev": True,
                        "camera_anchor_unit_id": "segment_11_镜头01_首帧",
                        "camera_anchor_path": anchor_rel,
                        "target_path": seg12_tail_rel,
                        "source_frame": str(src_12_e.relative_to(proj)).replace("\\", "/"),
                        "exact_person_count": 2,
                        "refs": [
                            str(src_12_e.relative_to(proj)).replace("\\", "/"),
                            anchor_rel,
                            str(char_comp.relative_to(proj)).replace("\\", "/"),
                        ],
                        "image_prompt": "Keep exact doorway tripod framing from Image 2 star anchor while shifting gaze per Image 1 and Image 3.",
                        "visual_spec": _make_v3_visual_spec(["clean_source", "star_anchor_two_characters_doorway", "character_composite"]),
                    },
                ],
            }
            (work_dir / "待生图帧清单.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

            buf = io.StringIO()
            args = SimpleNamespace(
                work_dir=str(work_dir),
                project_root="",
                project_dir="",
                episode="第04集",
                max_per_window=50,
                elastic_cap=60,
                max_per_batch=6,
                window="all",
                no_materialize=False,
                replan_all=True,
                skip_cuts_check=True,
                skip_alignment_check=True,
                v3=True,
                aspect_ratio="9:16",
                multi_char_bg="white",
            )
            with redirect_stdout(buf):
                batch_ops.cmd_plan_batches(args)
            plan = json.loads(buf.getvalue())

            # 1) reuse_prev_end 单元不得排入待生图批次，必须被记录在 reused_prev_end_units
            self.assertEqual(plan["total_pending_base_units"], 3)
            self.assertEqual(plan["reused_prev_end_count"], 1)
            self.assertEqual(plan["reused_prev_end_units"][0]["unit"], "segment_12_镜头01_首帧")
            self.assertEqual(plan["reused_prev_end_units"][0]["reuse_source_unit_id"], "segment_11_镜头01_尾帧")

            # 2) Wave 4 尾帧 jobs.json 保留星形锚点 Image 2 绑定
            all_jobs = []
            for bdir_str in plan["materialized_batches"]:
                b_jobs = json.loads((Path(bdir_str) / "jobs.json").read_text(encoding="utf-8"))["jobs"]
                all_jobs.extend(b_jobs)
            unit_ids = {j["unit"] for j in all_jobs}
            self.assertNotIn("segment_12_镜头01_首帧", unit_ids)
            seg12_tail_job = next(j for j in all_jobs if j["unit"] == "segment_12_镜头01_尾帧")
            self.assertEqual(seg12_tail_job["refs"][1], anchor_rel)
            self.assertEqual(seg12_tail_job["same_segment_first_frame_ref"], anchor_rel)

    def test_organize_materializes_and_enforces_chain_seam_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj, work_dir, kf_dir = self._setup_workspace(td)
            anchor_rel = "分集/第04集/首尾及关键帧/segment_11_镜头01_首帧.png"
            seg11_tail_rel = "分集/第04集/首尾及关键帧/segment_11_镜头01_尾帧.png"
            seg12_start_rel = "分集/第04集/首尾及关键帧/segment_12_镜头01_首帧.png"

            manifest = {
                "schema_version": "3.0",
                "units": [
                    {
                        "unit": "segment_11_镜头01_首帧",
                        "frame_type": "首帧",
                        "target_path": anchor_rel,
                    },
                    {
                        "unit": "segment_11_镜头01_尾帧",
                        "frame_type": "尾帧",
                        "need_tail_frame": True,
                        "camera_anchor_unit_id": "segment_11_镜头01_首帧",
                        "camera_anchor_path": anchor_rel,
                        "target_path": seg11_tail_rel,
                    },
                    {
                        "unit": "segment_12_镜头01_首帧",
                        "frame_type": "首帧",
                        "chain_from_prev": True,
                        "reuse_prev_end": True,
                        "reuse_source_unit_id": "segment_11_镜头01_尾帧",
                        "reuse_source_path": seg11_tail_rel,
                        "camera_anchor_unit_id": "segment_11_镜头01_首帧",
                        "camera_anchor_path": anchor_rel,
                        "target_path": seg12_start_rel,
                    },
                ],
            }
            (work_dir / "待生图帧清单.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            (work_dir / "当前制作审核分类.json").write_text(
                json.dumps({"segment_11_镜头01_尾帧": {"category": "审核通过"}}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            # A) 上游 11_尾帧 缺失时，organize 必须非零阻断（CHAIN_SEAM_SOURCE_MISSING）
            _write_png(proj / anchor_rel, b"\x11\x22\x33")
            err_buf = io.StringIO()
            with self.assertRaises(SystemExit) as cm:
                with redirect_stderr(err_buf):
                    batch_ops.cmd_organize(SimpleNamespace(project_root=str(proj), project_dir="", episode="第04集", force=False))
            self.assertEqual(cm.exception.code, 2)
            err_json = json.loads(err_buf.getvalue())
            self.assertEqual(err_json["status"], "PHASE2_ORGANIZE_CHAIN_SEAM_FAIL")
            self.assertTrue(any("CHAIN_SEAM_SOURCE_MISSING" in e for e in err_json["chain_seam_audit"]["errors"]))

            # B) 上游 11_尾帧 归位后，organize 自动零成本同源物化 12_首帧并 PASS，同步审核分类
            src_sha = _write_png(proj / seg11_tail_rel, b"\x44\x55\x66")
            out_buf = io.StringIO()
            with redirect_stdout(out_buf):
                batch_ops.cmd_organize(SimpleNamespace(project_root=str(proj), project_dir="", episode="第04集", force=False))
            ok_json = json.loads(out_buf.getvalue())
            self.assertEqual(ok_json["status"], "PHASE2_ORGANIZE_OK")
            self.assertTrue(ok_json["chain_seam_audit"]["passed"])
            self.assertEqual(ok_json["chain_seam_audit"]["synced_count"], 1)
            self.assertEqual(hashlib.sha256((proj / seg12_start_rel).read_bytes()).hexdigest().upper(), src_sha)
            cls_after = json.loads((work_dir / "当前制作审核分类.json").read_text(encoding="utf-8"))
            self.assertEqual(cls_after["segment_12_镜头01_首帧"]["category"], "审核通过")
            self.assertEqual(cls_after["segment_12_镜头01_首帧"]["sha256"], src_sha)

            # C) 若 12_首帧 被误重绘导致哈希漂移，非 force organize 必须阻断（CHAIN_SEAM_SHA256_MISMATCH）
            _write_png(proj / seg12_start_rel, b"\x99\x88\x77")
            err_buf2 = io.StringIO()
            with self.assertRaises(SystemExit) as cm2:
                with redirect_stderr(err_buf2):
                    batch_ops.cmd_organize(SimpleNamespace(project_root=str(proj), project_dir="", episode="第04集", force=False))
            self.assertEqual(cm2.exception.code, 2)
            err_json2 = json.loads(err_buf2.getvalue())
            self.assertTrue(any("CHAIN_SEAM_SHA256_MISMATCH" in e for e in err_json2["chain_seam_audit"]["errors"]))

            # D) 加 --force 重新同源同步恢复一致后 PASS
            out_buf2 = io.StringIO()
            with redirect_stdout(out_buf2):
                batch_ops.cmd_organize(SimpleNamespace(project_root=str(proj), project_dir="", episode="第04集", force=True))
            ok_json2 = json.loads(out_buf2.getvalue())
            self.assertEqual(ok_json2["status"], "PHASE2_ORGANIZE_OK")
            self.assertEqual(hashlib.sha256((proj / seg12_start_rel).read_bytes()).hexdigest().upper(), src_sha)


if __name__ == "__main__":
    unittest.main()
