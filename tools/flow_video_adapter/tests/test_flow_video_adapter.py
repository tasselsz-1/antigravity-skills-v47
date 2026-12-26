"""`tools/flow_video_adapter` 100% 离线单元测试（零网络、零积分、零源目录改写）。"""
from __future__ import annotations

import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.flow_video_adapter import (
    MAX_PURE_COLOR_REFS,
    estimate_omni_credits,
    is_grayscale_storyboard_path,
    load_anime_episode,
    parse_jimeng_prompt_file,
    recommend_split_plan,
    stage_flow_runner_workspace,
    validate_video_profile,
    write_sealed_manifest,
)
from tools.flow_video_adapter.cli import main as cli_main


_SEEDANCE25_SAMPLE = """【第01段｜趣事钩子｜全片00:00—00:15｜生成15秒】
仅参考 {{Mixed 1}} 故事板的镜头设计、动作和节奏。
{{Mixed 2}} @图1：refs/示例主角A.jpg
{{Mixed 3}} @图2：refs/陆奇奇.jpg
{{Mixed 4}} @图3：refs/周小墨.jpg
{{Mixed 5}} @图4：refs/道具_纸盒小赛车.png
{{Mixed 6}} @图5：refs/场景_校园走廊赛道.png
{{Mixed 1}} @图6：ep02/storyboards/故事板_S01.png
场景：第1场 小学校园走廊赛道 日 内
空间关系：校园走廊赛道左斜坡、中右靶心垫、最右垃圾桶。
道具与动作：小赛车从左斜坡冲下并扎进垃圾桶。

镜头1｜00.00—04.00秒
镜头：宽敞校园走廊赛道少儿大远景。
画面：奇奇蹲在左斜坡后放车。
台词：00.30—03.70秒 陆奇奇：“无敌纸盒小赛车冲下塑料斜坡——”
背景音效：轻快木琴乐。

镜头2｜04.00—07.50秒
镜头：低机位动态跟随中近景。
画面：小赛车沿浅蓝斜坡冲过红白靶心。
台词：无。

镜头3｜07.50—11.00秒
镜头：走廊靠窗护栏处单一垃圾桶紧凑大近景特写。
画面：紧接小赛车深扎进垃圾桶开口内。
台词：07.80—10.70秒 陆奇奇：“哎呀！刹不住啦，”

镜头4｜11.00—15.00秒
镜头：宽敞走廊少儿全景。
画面：奇奇居中抱头大喊，示例主角A捂嘴笑。
台词：11.30—14.70秒 陆奇奇：“怎么又一头扎进垃圾桶里！”

结束状态：小赛车扎进垃圾桶。
全段禁止项：不加硬字幕和水印。
"""

_LEGACY_EP01_SAMPLE = """【第07段｜测试同机位｜全片01:30—01:45｜生成15秒】
@图1：refs/示例主角A.jpg；@图2：refs/陆奇奇.jpg；@图3：refs/场景_客厅.png；@图4：ep01/storyboards/故事板_S07.png。
场景：示例主角A家客厅

镜头1｜本段0—3.5秒
画面：客厅全景，示例主角A思考。

镜头2｜本段3.5—7.5秒
画面：同客厅全景近景，示例主角A蹲下检查。

镜头3｜本段7.5—11秒
画面：同场景连贯推进，示例主角A拖出湿球鞋。

镜头4｜本段11—15秒
画面：同机位客厅全景，众人恍然大悟。

台词（依剧情顺序，各说一次）：
示例主角A：“原来在这里！”
结束状态：找到源头。
禁止项：内嵌字幕。
"""


class TestFlowVideoAdapter(unittest.TestCase):
    def test_omni_credit_tiers(self) -> None:
        self.assertEqual(estimate_omni_credits(5), 15.0)
        self.assertEqual(estimate_omni_credits(10, include_upscale_1080p=True), 30.0)
        self.assertEqual(estimate_omni_credits(10) + estimate_omni_credits(5), 45.0)
        self.assertEqual(estimate_omni_credits(15, include_upscale_1080p=False), 60.0)
        self.assertEqual(estimate_omni_credits(15, include_upscale_1080p=True), 65.0)
        with self.assertRaises(ValueError):
            estimate_omni_credits(16)

    def test_account_and_storyboard_guards(self) -> None:
        self.assertEqual(validate_video_profile("account_2"), "account_2")
        self.assertEqual(validate_video_profile("account_1"), "account_1")
        with self.assertRaises(ValueError):
            validate_video_profile("account_3")
        self.assertTrue(is_grayscale_storyboard_path("ep02/storyboards/故事板_S01.png"))
        self.assertFalse(is_grayscale_storyboard_path("ep01/storyboards/_refs/多人物合一_铁三角.png"))
        self.assertFalse(is_grayscale_storyboard_path("refs/示例主角A.jpg"))

    def test_parse_seedance25_and_split_continuity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_dir = root / "ep02" / "prompts"
            p_dir.mkdir(parents=True)
            pf = p_dir / "2_视频_S01.txt"
            pf.write_text(_SEEDANCE25_SAMPLE, encoding="utf-8")

            spec = parse_jimeng_prompt_file(pf)
            self.assertEqual(spec.format_kind, "seedance25")
            self.assertEqual(spec.segment_id, "S01")
            self.assertEqual(len(spec.shots), 4)
            self.assertEqual(len(spec.color_refs), 5)
            self.assertEqual(spec.storyboard_path, "ep02/storyboards/故事板_S01.png")
            self.assertTrue(any("STORYBOARD_STRIPPED" in w for w in spec.warnings))
            self.assertTrue(any("SUBSPACE_TRACKING_RISK" in w for w in spec.warnings))

            # 镜3含"紧接"强连贯且镜4为全景硬切 -> 自动豁免不强拆 2->3，改在 3->4 拆 10s+5s
            plan = recommend_split_plan(spec)
            self.assertEqual(plan.split_after_shot, 3)
            self.assertEqual([p.gen_duration_sec for p in plan.parts], [10, 5])
            self.assertEqual(plan.total_credits_with_1080p, 45.0)
            self.assertEqual(plan.saved_credits_with_1080p, 20.0)
            self.assertTrue(all(p.zero_credit_1080p for p in plan.parts))

    def test_parse_legacy_ep01_flags_ambiguous_same_camera(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_dir = root / "ep01" / "prompts"
            p_dir.mkdir(parents=True)
            pf = p_dir / "2_视频_S07.txt"
            pf.write_text(_LEGACY_EP01_SAMPLE, encoding="utf-8")

            spec = parse_jimeng_prompt_file(pf)
            self.assertEqual(spec.format_kind, "legacy")
            self.assertEqual(spec.segment_id, "S07")
            self.assertEqual(len(spec.color_refs), 3)
            self.assertTrue(any("AMBIGUOUS_SAME_CAMERA(镜头4)" in w for w in spec.warnings))
            self.assertEqual(len(spec.dialogues), 1)

    def test_stage_runner_workspace_and_reject_invalid_refs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            refs = root / "refs"
            refs.mkdir()
            for name in ("示例主角A.jpg", "陆奇奇.jpg", "周小墨.jpg", "道具_纸盒小赛车.png", "场景_校园走廊赛道.png"):
                (refs / name).write_bytes(b"fake")
            (root / "series.json").write_text(json.dumps({"title": "测试剧", "ratio": "16:9"}), encoding="utf-8")
            ep_dir = root / "ep02"
            (ep_dir / "prompts").mkdir(parents=True)
            (ep_dir / "episode.json").write_text(json.dumps({"title": "测试集"}), encoding="utf-8")
            (ep_dir / "prompts" / "2_视频_S01.txt").write_text(_SEEDANCE25_SAMPLE, encoding="utf-8")

            out_ws = root / "flow_ws"
            job = stage_flow_runner_workspace(
                ep_dir,
                output_workspace=out_ws,
                segment_ids=["S01"],
                split_overrides={"S01": 3},
                flow_profile="account_2",
            )
            self.assertEqual(job["source_mode"], "anime_s3")
            self.assertEqual(job["estimated_total_credits_720p"], 45.0)
            self.assertEqual(len(job["parts"]), 2)

            cuts_fp = Path(job["cuts_csv"])
            manifest_fp = Path(job["feeding_manifest"])
            self.assertTrue(cuts_fp.is_file())
            self.assertTrue(manifest_fp.is_file())

            with cuts_fp.open(encoding="utf-8-sig") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual([r["segment"] for r in rows], ["segment_01", "segment_02"])
            self.assertEqual([int(r["gen_duration_sec"]) for r in rows], [10, 5])

            manifest = json.loads(manifest_fp.read_text(encoding="utf-8"))
            self.assertEqual(manifest["total_segments"], 2)
            self.assertEqual(manifest["estimated_total_flow_credits"], 45.0)
            for seg in manifest["segments"]:
                self.assertLessEqual(len(seg["multimodal_ingredients_list"]), MAX_PURE_COLOR_REFS)
                self.assertFalse(any("故事板_" in x for x in seg["multimodal_ingredients_list"]))

            # 强拒传入黑白故事板
            with self.assertRaises(ValueError):
                stage_flow_runner_workspace(
                    ep_dir,
                    output_workspace=root / "bad_ws_sb",
                    segment_ids=["S01"],
                    image_overrides={"S01_PartA": ["ep02/storyboards/故事板_S01.png"]},
                )

            # 强拒传入 >6 张彩图
            with self.assertRaises(ValueError):
                stage_flow_runner_workspace(
                    ep_dir,
                    output_workspace=root / "bad_ws_7",
                    segment_ids=["S01"],
                    image_overrides={"S01_PartA": [f"refs/img{i}.png" for i in range(7)]},
                )

            # 强拒 3 号账号生视频
            with self.assertRaises(ValueError):
                stage_flow_runner_workspace(
                    ep_dir,
                    output_workspace=root / "bad_ws_acct",
                    segment_ids=["S01"],
                    flow_profile="account_3",
                )

            # CLI inspect & split-plan 冒烟
            self.assertEqual(cli_main(["inspect", "--episode-dir", str(ep_dir)]), 0)
            self.assertEqual(cli_main(["split-plan", "--episode-dir", str(ep_dir), "--split", "S01=3"]), 0)

            # 封板清单 SHA-256 校验
            fake_mp4 = out_ws / "final.mp4"
            fake_mp4.write_bytes(b"mp4-bytes")
            sealed = write_sealed_manifest(
                out_ws / "SEALED.json",
                episode="ep02",
                segment="S01",
                deliverable_path=fake_mp4,
                parts=[{"part_id": "segment_01"}],
                flow_profile="account_2",
                flow_project_id="proj-1",
            )
            self.assertEqual(sealed["status"], "SEALED")
            self.assertEqual(len(sealed["deliverable"]["sha256"]), 64)


if __name__ == "__main__":
    unittest.main()
