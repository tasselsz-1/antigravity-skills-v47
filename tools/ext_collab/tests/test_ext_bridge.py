"""Persistent automated unit & black-box integration tests for tools/ext_collab."""

from __future__ import annotations


def setUpModule():
    from tools.ext_collab.tests._official_ledger_isolation import isolate_official_ledger

    isolate_official_ledger()

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[3]
EXT_DIR = ROOT / "tools" / "ext_collab"
EXT_BRIDGE = EXT_DIR / "ext_bridge.py"
FLOW_RUNNER = ROOT / ".agents" / "skills" / "video-recreation" / "scripts" / "flow_image_runner.py"
BATCH_OPS = ROOT / ".agents" / "skills" / "video-recreation" / "scripts" / "batch_ops.py"
PILOT_EP = ROOT / "pilot_test" / "pilot_v46_p1p2" / "中间文件" / "在制工作区" / "第01集"

VALID_5SLOT_REMEDY = (
    "1) Shot & Framing: medium close-up at eye level with stable three-quarter composition matching IMAGE 1. "
    "2) Subject & Action: Lin Shu wearing a clean navy wool coat raises her right hand steadily toward the wooden counter with five natural fingers. "
    "3) Environment & Lighting: quiet vintage tea room from IMAGE 2 with warm side window light and crisp wooden shelves. "
    "4) Consistency Anchors: exact facial bone structure and hairstyle from IMAGE 3, zero drift. "
    "5) Quality & Cleanliness: film grain realism, no text, no watermark, no extra limbs, no distortion."
)

R1_REASONS = {
    "镜01_首": "林舒身着藏青大衣端坐窗边木桌前抬头望向窗外，中景构图光影贴合源帧且五官比例自然",
    "镜02_首": "老周双手捧起青瓷茶壶微倾倒茶，特写镜头手指根数准确且茶水雾气层次干净利落",
    "镜03_首": "走廊纵深全景中苏晚转身回眸，暖黄壁灯映照肩线轮廓与走廊门框透视完全吻合",
    "镜04_首": "陈医生身穿白大褂站在档案柜旁低头翻阅病历，近景面部骨相还原母图且袖口褶皱真实",
    "镜05_首": "雨夜街头远景里黑色轿车停靠霓虹灯牌下，湿滑柏油路倒影自然且无任何文字乱码",
    "镜06_首": "书房顶光中景内林舒俯身拉开红木抽屉取出信封，神态凝重且桌面台灯位置严格锁定",
    "镜07_首": "候选三虽人物神态最接近但右手多出一截指节且木桌边缘透视歪斜，需改五槽提示词重绘",
    "镜08_首": "该镜雨巷追逐画面被 Flow 终态策略拦截报错 exit 47 且零有效成图，须直转救急清单",
}


def run_cli(args: list[str | Path], *, expect_code: int | None = 0) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [sys.executable, *[str(a) for a in args]],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if expect_code is not None and proc.returncode != expect_code:
        raise AssertionError(
            f"CLI exit mismatch (expected {expect_code}, got {proc.returncode}): {args}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def run_bridge(args: list[str | Path], *, expect_code: int | None = 0) -> subprocess.CompletedProcess[str]:
    return run_cli([EXT_BRIDGE, *args], expect_code=expect_code)


def make_png(path: Path, color: tuple[int, int, int], label: str, size: tuple[int, int] = (640, 360)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([8, 8, size[0] - 8, size[1] - 8], outline=(255, 255, 255), width=2)
    draw.text((20, 20), label, fill=(255, 255, 255))
    img.save(path, format="PNG")
    return path


class TestBlock0AndBlock1Assets(unittest.TestCase):
    """Verify CLI subcommand registration, prompt templates, Gemini Skill, and status scanner."""

    def test_all_nine_subcommands_registered(self) -> None:
        out = run_bridge(["--help"]).stdout
        for sub in (
            "status",
            "pack-w2",
            "pack-w3",
            "validate-p1",
            "pack-p1-audit",
            "merge-p1-audit",
            "pack-p2-qc",
            "apply-p2-qc",
            "extract-fallback",
        ):
            self.assertIn(sub, out, f"missing subcommand: {sub}")

    def test_templates_and_gemini_skill_contracts(self) -> None:
        for tpl_name in ("01_aistudio_w2_director_bible.md", "02_aistudio_w2_w3_prompts.md"):
            fp = EXT_DIR / "templates" / tpl_name
            self.assertTrue(fp.is_file(), f"missing template {fp}")
            lines = fp.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), 120, f"{tpl_name} exceeded 120 lines: {len(lines)}")

        skill_dir = EXT_DIR / "gemini_skills" / "video-recreation-qc"
        skill_md = skill_dir / "SKILL.md"
        self.assertTrue(skill_md.is_file())
        raw = skill_md.read_text(encoding="utf-8")
        self.assertTrue(raw.startswith("---\n") or raw.startswith("---\r\n"))
        parts = re.split(r"^---\s*$", raw, maxsplit=2, flags=re.MULTILINE)
        self.assertEqual(len(parts), 3, "invalid YAML frontmatter in Gemini SKILL.md")
        fm, body = parts[1], parts[2]
        m_name = re.search(r"^name:\s*([a-z0-9-]+)\s*$", fm, flags=re.MULTILINE)
        self.assertIsNotNone(m_name)
        assert m_name is not None
        self.assertLessEqual(len(m_name.group(1)), 64)
        self.assertLessEqual(len(body.splitlines()), 500)

        for ref_name in ("03_p1_audit.md", "04_p2_flow4x_qc.md", "05_fix_diagnose.md"):
            self.assertTrue((skill_dir / "references" / ref_name).is_file(), f"missing {ref_name}")

        self.assertTrue((EXT_DIR / "RUNBOOK_ZERO_AGY.md").is_file())

    def test_status_creates_state_and_resume_md(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ext_b0_") as td:
            ep_work = Path(td) / "proj" / "中间文件" / "在制工作区" / "第01集"
            ep_work.mkdir(parents=True)
            res = json.loads(run_bridge(["status", "--episode-dir", ep_work, "--json"]).stdout)
            self.assertEqual(res["episode"], "第01集")
            self.assertTrue((ep_work / "_ext_handoff" / "ext_state.json").is_file())
            self.assertTrue((ep_work / "_ext_handoff" / "RESUME_NOW.md").is_file())


class TestBlock2P1Pipeline(unittest.TestCase):
    """Verify P1 pack-w2/w3, offline lint gates, 30-frame <=10 board packing, and merge-p1-audit."""

    def _build_v49_episode(self, root: Path) -> tuple[Path, dict]:
        ep = "第01集"
        work = root / "中间文件" / "在制工作区" / ep
        refs_dir = root / "中间文件" / "原片分析" / ep / "ref_clean_frames"
        refs_dir.mkdir(parents=True)
        work.mkdir(parents=True)
        for i in range(1, 31):
            Image.new("RGB", (640, 360), (30 + i * 5, 50, 90)).save(
                refs_dir / f"seg_{i:02d}_shot_{i:02d}_first_净参考.jpg",
                format="JPEG",
            )

        vspec = {
            "ref_roles": ["clean_source_camera_composition_ref"],
            "camera_and_horizon": "50mm eye-level medium shot",
            "spatial_layers": {"foreground": "table", "midground": "subject", "background": "wall"},
            "lighting_vector": "warm 3400K left side light",
            "exact_person_count": 1,
            "subjects_inventory": [
                {
                    "identity_or_garment": "Lin",
                    "grid_pos": "center",
                    "torso_angle": "30deg",
                    "left_hand": "resting",
                    "right_hand": "cup",
                    "gaze_target": "right",
                }
            ],
        }
        good_prompt = (
            "1) Reference Mapping & Format: 16:9 composition locking Image 1 framing, Image 2 scene lighting, Image 3 identity. "
            "2) Camera & Horizon: 50mm eye-level medium shot with natural horizon. "
            "3) Subjects, Distinct Bone Structures & Non-Staged Pose: Exactly 1 young woman with square jaw looking right, non-staged natural expression. "
            "4) Spatial Layers & Environment Cleanliness: wooden desk foreground, clean stone wall background, zero flags, zero signs, zero text. "
            "5) Lighting & Style: warm 3400K afternoon side light, refined 2D anime rendering, strictly no watermarks, no logos, no subtitles."
        )
        bible = {
            "schema": "episode_director_bible_v49",
            "episode": ep,
            "micro_scenes": [{"micro_scene_id": "ms_01", "title": "Opening", "segments": ["segment_01", "segment_02", "segment_03"]}],
            "characters": [
                {"role_id": "角色01", "new_name": "林岚", "portrait_ref": f"分集/{ep}/人物/角色01_林岚_肖像.png", "subject_ref": f"分集/{ep}/人物/角色01_林岚_主体.png"},
                {"role_id": "角色02", "new_name": "沈默", "portrait_ref": f"分集/{ep}/人物/角色02_沈默_肖像.png", "subject_ref": f"分集/{ep}/人物/角色02_沈默_主体.png"},
            ],
            "scenes": [{"scene_id": "场景01", "scene_name": "书房_日间完好态", "master_ref": "场景参考/场景01_书房_日间完好态_母图.png"}],
            "segments": [
                {"segment": "segment_01", "shot_ids": ["shot_01"], "characters_in_shot": []},
                {"segment": "segment_02", "shot_ids": ["shot_02"], "characters_in_shot": ["角色01_林岚"]},
                {"segment": "segment_03", "shot_ids": ["shot_03"], "characters_in_shot": ["角色01_林岚", "角色02_沈默"]},
            ],
        }
        style_cast = {
            "episode": ep,
            "style_id": "S079",
            "style_name": "TestStyle",
            "visual_style_en": "refined 2D anime rendering",
            "characters": {
                "角色01_林岚": {"role_id": "角色01", "new_name": "林岚", "portrait_path": f"分集/{ep}/人物/角色01_林岚_肖像.png", "subject_path": f"分集/{ep}/人物/角色01_林岚_主体.png"},
                "角色02_沈默": {"role_id": "角色02", "new_name": "沈默", "portrait_path": f"分集/{ep}/人物/角色02_沈默_肖像.png", "subject_path": f"分集/{ep}/人物/角色02_沈默_主体.png"},
            },
            "scenes": {"场景01_书房_日间完好态": {"scene_id": "场景01", "master_path": "场景参考/场景01_书房_日间完好态_母图.png"}},
        }
        stage_a = {
            "schema_version": "4.9",
            "episode": ep,
            "author_agent": "aistudio-gemini",
            "author_run_id": "aistudio_run_01",
            "units": [
                {"unit_id": "角色01_林岚_肖像", "type": "character_portrait", "image_refs": [], "visual_spec": vspec, "image_prompt": good_prompt},
                {"unit_id": "场景01_书房_日间完好态_母图", "type": "scene", "image_refs": [], "visual_spec": vspec, "image_prompt": good_prompt},
                {"unit_id": "角色01_林岚_主体", "type": "character_subject", "image_refs": [f"分集/{ep}/人物/角色01_林岚_肖像.png"], "visual_spec": vspec, "image_prompt": good_prompt},
            ],
        }
        ms01 = {
            "schema_version": "4.9",
            "episode": ep,
            "micro_scene_id": "ms_01",
            "author_agent": "aistudio-gemini",
            "author_run_id": "aistudio_run_01",
            "segments": [
                {
                    "segment": "segment_01",
                    "shot": "镜头01",
                    "shot_ids": ["shot_01"],
                    "first_frame_unit_id": "segment_01_镜头01_首帧",
                    "exact_person_count": 0,
                    "image_refs": [f"中间文件/原片分析/{ep}/ref_clean_frames/seg_01_shot_01_first_净参考.jpg", "场景参考/场景01_书房_日间完好态_母图.png"],
                    "visual_spec": {**vspec, "exact_person_count": 0},
                    "image_prompt": good_prompt,
                    "video_model": "Veo 3.1 Lite",
                    "model_route": "Veo 3.1 Lite | 6s",
                    "handles_sec": 0.5,
                    "video_assets": {"end_frame": None},
                    "video_prompt": "[1. Subject] empty study [2. Action] soft dust floating gently",
                    "dialogue_lines": [],
                },
                {
                    "segment": "segment_02",
                    "shot": "镜头02",
                    "shot_ids": ["shot_02"],
                    "first_frame_unit_id": "segment_02_镜头02_首帧",
                    "exact_person_count": 1,
                    "image_refs": [f"中间文件/原片分析/{ep}/ref_clean_frames/seg_02_shot_02_first_净参考.jpg", "场景参考/场景01_书房_日间完好态_母图.png", f"分集/{ep}/人物/角色01_林岚_肖像.png"],
                    "visual_spec": vspec,
                    "image_prompt": good_prompt,
                    "video_model": "Omni Flash 1.2",
                    "model_route": "Omni Flash 1.2 | Ingredients | 7s",
                    "handles_sec": 1.0,
                    "video_assets": {"end_frame": None},
                    "video_prompt": "[1. Subject] Lin [2. Action] subtle breathing continuation [7. Audio] 你好。",
                    "dialogue_lines": [{"speaker": "林岚", "tts_routing": "SKIP_FLOW_OMNI_NATIVE"}],
                },
                {
                    "segment": "segment_03",
                    "shot": "镜头03",
                    "shot_ids": ["shot_03"],
                    "first_frame_unit_id": "segment_03_镜头03_首帧",
                    "exact_person_count": 2,
                    "image_refs": [f"中间文件/原片分析/{ep}/ref_clean_frames/seg_03_shot_03_first_净参考.jpg", "场景参考/场景01_书房_日间完好态_母图.png", f"中间文件/在制工作区/{ep}/角色合集缓存/合集_林岚_沈默_肖像.png"],
                    "visual_spec": {**vspec, "exact_person_count": 2},
                    "image_prompt": good_prompt,
                    "video_model": "Omni Flash 1.2",
                    "model_route": "Omni Flash 1.2 | Ingredients | 8s",
                    "handles_sec": 0.0,
                    "need_tail_frame": True,
                    "tail_frame": {
                        "unit_id": "segment_03_镜头03_尾帧",
                        "exact_person_count": 2,
                        "image_refs": [f"中间文件/原片分析/{ep}/ref_clean_frames/seg_04_shot_04_first_净参考.jpg", f"分集/{ep}/首尾及关键帧/segment_03_镜头03_首帧.png", f"中间文件/在制工作区/{ep}/角色合集缓存/合集_林岚_沈默_肖像.png"],
                        "visual_spec": {**vspec, "exact_person_count": 2},
                        "image_prompt": good_prompt,
                    },
                    "video_assets": {"end_frame": f"分集/{ep}/首尾及关键帧/segment_03_镜头03_尾帧.png"},
                    "video_prompt": "[1. Subject] two characters talking",
                    "dialogue_lines": [],
                },
            ],
        }
        (work / "episode_director_bible.json").write_text(json.dumps(bible, ensure_ascii=False), encoding="utf-8")
        (work / "style_and_cast.json").write_text(json.dumps(style_cast, ensure_ascii=False), encoding="utf-8")
        (work / "stage_a_prompts.json").write_text(json.dumps(stage_a, ensure_ascii=False), encoding="utf-8")
        (work / "scene_prompts_s01.json").write_text(json.dumps(ms01, ensure_ascii=False), encoding="utf-8")
        return work, ms01

    def test_p1_end_to_end_lint_boards_and_merge(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ext_b2_") as td:
            work, ms01 = self._build_v49_episode(Path(td) / "proj")
            good_prompt = ms01["segments"][0]["image_prompt"]

            # 1. Valid V4.9 passes lint
            r_ok = json.loads(run_bridge(["validate-p1", "--episode-dir", work, "--json"]).stdout)
            self.assertTrue(r_ok["passed"])
            self.assertEqual(r_ok["error_count"], 0)

            # 2. pack-w3 whitelist includes multi-char composite
            r_w3 = json.loads(run_bridge(["pack-w3", "--episode-dir", work, "--force", "--json"]).stdout)
            wl = json.loads(Path(r_w3["packed"][0]["upload_list"]).read_text(encoding="utf-8"))["whitelist"]
            self.assertIn("中间文件/在制工作区/第01集/角色合集缓存/合集_林岚_沈默_肖像.png", wl["image3_multi_char_composites"])

            # 3. 30-frame stress test on pack-p1-audit -> <=10 attachments + inline-rules
            r_stress = json.loads(
                run_bridge(["pack-p1-audit", "--episode-dir", work, "--scope", "stage_a", "--inline-rules", "--json"]).stdout
            )
            p0 = r_stress["packed"][0]
            self.assertLessEqual(p0["boards_count"], 9)
            self.assertLessEqual(p0["total_attachments"], 10)
            self.assertTrue(Path(p0["inline_md"]).is_file())

            # 4. Negative lint mutations
            mut = json.loads(json.dumps(ms01))
            mut["segments"][0]["video_model"] = "Veo 3.1 Fast"
            mut["segments"][0]["video_assets"]["end_frame"] = "x.png"
            mut["segments"][0]["video_prompt"] = "Hold posture until end, Elon Musk enters"
            mut["segments"][1]["image_prompt"] = good_prompt + " 中文混入"
            mut["segments"][1]["image_refs"][2] = "场景参考/错误卡.png"
            (work / "scene_prompts_s01.json").write_text(json.dumps(mut, ensure_ascii=False), encoding="utf-8")
            r_bad = json.loads(run_bridge(["validate-p1", "--episode-dir", work, "--json"], expect_code=1).stdout)
            bad_codes = {i["code"] for i in r_bad["issues"]}
            for must in (
                "RETIRED_MODEL_BANNED",
                "HANDLES_END_FRAME_FORBIDDEN",
                "HOLD_POSTURE_FORBIDDEN",
                "PUBLIC_FIGURE_NAME_LEAK",
                "NON_ENGLISH_IMAGE_PROMPT",
                "SINGLE_PERSON_IMAGE3_NOT_CHAR",
            ):
                self.assertIn(must, bad_codes)
            (work / "scene_prompts_s01.json").write_text(json.dumps(ms01, ensure_ascii=False), encoding="utf-8")

            # 5. merge-p1-audit negative gates + pass
            aud_dir = work / "_ext_handoff" / "p1_audit"
            aud_dir.mkdir(parents=True, exist_ok=True)
            (aud_dir / "audit_stage_a.json").write_text(
                json.dumps(
                    {
                        "schema_version": "4.9",
                        "episode": "第01集",
                        "scope": "stage_a",
                        "status": "PASS",
                        "units": {
                            "角色01_林岚_肖像": {"status": "PASS", "notes": "纯白底免冠胸像骨相独立清晰，无多余道具。"},
                            "场景01_书房_日间完好态_母图": {"status": "PASS", "notes": "空镜零人物且净空三禁全部合规。"},
                            "角色01_林岚_主体": {"status": "PASS", "notes": "仅引用对应肖像图，全身完整无武器。"},
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            r_m1 = json.loads(run_bridge(["merge-p1-audit", "--episode-dir", work, "--json"], expect_code=1).stdout)
            self.assertEqual(len(r_m1["missing_units"]), 4)

            ms_audit = {
                "schema_version": "4.9",
                "episode": "第01集",
                "scope": "ms_01",
                "status": "PASS",
                "units": {
                    "segment_01_镜头01_首帧": {"status": "PASS", "notes": "对照图板shot_01空镜构图与2槽refs完全合规。"},
                    "segment_02_镜头02_首帧": {"status": "PASS", "notes": "对照图板shot_02单人中景右望视线与3槽refs合规。"},
                    "segment_03_镜头03_首帧": {"status": "PASS", "notes": "双人同框正确指向角色合集缓存肖像路径。"},
                    "segment_03_镜头03_尾帧": {"status": "PASS", "notes": "尾帧Image2正确指向同段首帧，人数与构图一致。"},
                },
            }
            (aud_dir / "audit_ms_01.json").write_text(json.dumps(ms_audit, ensure_ascii=False), encoding="utf-8")
            r_same = json.loads(
                run_bridge(
                    ["merge-p1-audit", "--episode-dir", work, "--inspector-agent", "aistudio-gemini", "--json"],
                    expect_code=1,
                ).stdout
            )
            self.assertTrue(any("SAME_AUTHOR_INSPECTOR_FORBIDDEN" in e for e in r_same["errors"]))

            r_ok_m = json.loads(run_bridge(["merge-p1-audit", "--episode-dir", work, "--json"]).stdout)
            self.assertTrue(r_ok_m["passed"])
            self.assertEqual(r_ok_m["audited_count"], 7)
            self.assertTrue(Path(r_ok_m["out_file"]).is_file())


class TestBlock3P2PipelineAndBlackBox(unittest.TestCase):
    """Verify P2 4x board packing, negative gates, dual-export, real Flow/batch_ops black-box & Round 2."""

    def _setup_batch(self, tmp: Path, *, include_terminal: bool = True) -> dict[str, Path]:
        proj = tmp / "demo_proj"
        ep = "第01集"
        work_dir = proj / "中间文件" / "在制工作区" / ep
        batch_dir = work_dir / "生成批次" / "批次01"
        refs_dir = proj / "场景参考"
        batch_dir.mkdir(parents=True, exist_ok=True)
        ledger_path = tmp / "ledger.json"

        ref_clean = make_png(proj / "中间文件" / "原片分析" / ep / "ref_clean_frames" / "seg_01_净参考.png", (40, 80, 120), "REF_CLEAN")
        ref_scene = make_png(refs_dir / "场景01_母图.png", (60, 100, 70), "REF_SCENE")
        ref_char = make_png(proj / "分集" / ep / "人物" / "角色01_林舒_肖像.png", (120, 70, 80), "REF_CHAR")

        uids = [f"镜{i:02d}_首" for i in range(1, 9 if include_terminal else 8)]
        jobs = []
        for i, uid in enumerate(uids, start=1):
            u_dir = batch_dir / uid
            u_dir.mkdir(parents=True, exist_ok=True)
            prompt_text = (
                f"1) Shot & Framing: medium shot #{i} matching IMAGE 1. "
                f"2) Subject & Action: character performs clear action #{i}. "
                f"3) Environment & Lighting: vintage room matching IMAGE 2. "
                f"4) Consistency Anchors: exact face from IMAGE 3. "
                f"5) Quality & Cleanliness: film realism, no text, no watermark."
            )
            p_file = u_dir / "完整提示词.txt"
            p_file.write_text(prompt_text, encoding="utf-8")
            jobs.append(
                {
                    "unit_id": uid,
                    "unit": uid,
                    "type": "keyframe",
                    "attempt": "初始",
                    "aspect_ratio": "16:9",
                    "output_dir": str(u_dir),
                    "target_path": str(proj / "分集" / ep / "首尾及关键帧" / f"{uid}.png"),
                    "prompt_file": str(p_file),
                    "image_prompt": prompt_text,
                    "image_refs": [str(ref_clean), str(ref_scene), str(ref_char)],
                    "reference_images": [str(ref_clean), str(ref_scene), str(ref_char)],
                    "exact_person_count": 1,
                    "visible_characters": ["林舒"],
                    "shot_scale": "中景",
                    "scene": "老茶馆",
                    "author_agent": "aistudio-gemini",
                    "author_run_id": "aistudio_run_001",
                }
            )

        jobs_fp = batch_dir / "jobs.json"
        jobs_fp.write_text(json.dumps({"batch_id": "批次01", "jobs": jobs}, ensure_ascii=False, indent=2), encoding="utf-8")

        flow_work = batch_dir / "_flow_work"
        run_cli(
            [
                FLOW_RUNNER,
                "plan",
                "--adapter",
                "video-recreation-p2",
                "--jobs-file",
                jobs_fp,
                "--work-dir",
                flow_work,
                "--ledger-path",
                ledger_path,
            ]
        )
        plan_doc = json.loads((flow_work / "flow_image_plan.json").read_text(encoding="utf-8"))
        state_jobs = {}
        for j in plan_doc["jobs"]:
            jid = str(j.get("job_id") or j.get("id") or j.get("unit_id"))
            uid = str(j.get("unit_id") or jid)
            out_f = str(j.get("out_file") or (batch_dir / uid / "初始.png"))
            if uid == "镜08_首":
                state_jobs[jid] = {
                    "status": "CONTENT_POLICY",
                    "exit_code": 47,
                    "model": "nano2",
                    "count": 4,
                    "error": "FLOW_CONTENT_POLICY_BLOCKED exit 47",
                    "candidates": [],
                    "out_file": out_f,
                }
                continue
            cands = []
            for idx in range(1, 5):
                cp = make_png(flow_work / "candidates" / jid / f"cand_{idx}.png", (30 * idx, 50 + 15 * idx, 90), f"{uid}_C{idx}")
                cands.append({"index": idx, "local_path": str(cp), "media_id": f"media_{jid}_{idx}"})
            grid = make_png(flow_work / "grids" / f"{jid}_grid.png", (70, 70, 90), f"{uid}_GRID", size=(1280, 720))
            state_jobs[jid] = {
                "status": "DONE",
                "model": "nano2",
                "count": 4,
                "selected_index": 1,
                "candidates": cands,
                "pick_grid": str(grid),
                "out_file": out_f,
                "sha256": "0" * 64,
                "media_id": f"media_{jid}_1",
                "same_image": False,
                "commit_note": "ok",
            }
        (flow_work / "flow_image_state.json").write_text(
            json.dumps({"version": 1, "flow_project_id": "test_proj", "jobs": state_jobs}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return {"work_dir": work_dir, "batch_dir": batch_dir, "flow_work": flow_work, "ledger": ledger_path}

    def _write_r1_reviews(self, round_dir: Path, overrides: dict | None = None, *, include_terminal: bool = True) -> None:
        overrides = overrides or {}
        p1_units = []
        for i in range(1, 7):
            uid = f"镜{i:02d}_首"
            item = {
                "unit_id": uid,
                "verdict": "PASS",
                "pick_index": (i % 4) + 1,
                "chosen_source": "INITIAL",
                "reason": R1_REASONS[uid],
                "remedy_category": "",
                "remedy_prompt": "",
                "defect_tags": [],
            }
            item.update(overrides.get(uid, {}))
            p1_units.append(item)

        p2_units = [
            {
                "unit_id": "镜07_首",
                "verdict": "REMEDY",
                "pick_index": 3,
                "chosen_source": "INITIAL",
                "reason": R1_REASONS["镜07_首"],
                "remedy_category": "prompt_fix",
                "remedy_prompt": VALID_5SLOT_REMEDY,
                "defect_tags": ["extra_finger"],
                **overrides.get("镜07_首", {}),
            }
        ]
        if include_terminal:
            p2_units.append(
                {
                    "unit_id": "镜08_首",
                    "verdict": "FALLBACK_REQUIRED",
                    "pick_index": None,
                    "chosen_source": "INITIAL",
                    "reason": R1_REASONS["镜08_首"],
                    "remedy_category": "",
                    "remedy_prompt": "",
                    "defect_tags": ["content_policy"],
                    **overrides.get("镜08_首", {}),
                }
            )
        round_dir.mkdir(parents=True, exist_ok=True)
        (round_dir / "page_01_review.json").write_text(
            json.dumps(
                {"schema_version": "4.9", "batch_id": "批次01", "round": 1, "page_index": 1, "inspector_agent": "gemini-desktop", "units": p1_units},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        (round_dir / "page_02_review.json").write_text(
            json.dumps(
                {"schema_version": "4.9", "batch_id": "批次01", "round": 1, "page_index": 2, "inspector_agent": "gemini-desktop", "units": p2_units},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    @unittest.skip("本工单只授权主链 batch_ops.py 黑盒，旧 Flow 黑盒需在 P2 环境单独运行")
    def test_p2_round1_negative_gates_real_blackbox_and_round2_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ext_b3_") as td:
            tmp = Path(td)
            env = self._setup_batch(tmp, include_terminal=True)
            work_dir, batch_dir, flow_work = env["work_dir"], env["batch_dir"], env["flow_work"]
            round1_dir = work_dir / "_ext_handoff" / "p2_qc" / "批次01" / "round1"

            # 1. pack-p2-qc Round 1 -> 6/page (7/10 and 3/10 attachments), 1920x1040 PNGs
            pack_r1 = json.loads(
                run_bridge(["pack-p2-qc", "--episode-dir", work_dir, "--batch", "批次01", "--round", "1", "--inline-rules", "--json"]).stdout
            )
            self.assertEqual(pack_r1["total_pages"], 2)
            self.assertEqual(pack_r1["pages"][0]["attachment_count"], 7)
            self.assertEqual(pack_r1["pages"][1]["attachment_count"], 3)
            with Image.open(pack_r1["pages"][0]["boards"][0]) as im:
                self.assertEqual(im.size, (1920, 1040))

            # 2. Negative gates (duplicate reason, boilerplate, short reason, bad remedy, Chinese remedy, terminal PASS, same agent)
            neg_cases = [
                {"镜07_首": {"reason": R1_REASONS["镜01_首"]}},
                {"镜06_首": {"reason": "林舒身着藏青大衣端坐窗边木桌前抬头望向窗外，中景构图光影贴合源帧且五官比例自然极了"}},
                {"镜02_首": {"reason": "还可以不错"}},
                {"镜07_首": {"remedy_prompt": "fix the hand please"}},
                {"镜07_首": {"remedy_prompt": VALID_5SLOT_REMEDY + " 修正右手"}},
                {"镜08_首": {"verdict": "PASS", "pick_index": 1}},
            ]
            for ov in neg_cases:
                self._write_r1_reviews(round1_dir, overrides=ov)
                run_bridge(["apply-p2-qc", "--episode-dir", work_dir, "--batch", "批次01", "--round", "1", "--json"], expect_code=1)
                self.assertFalse((batch_dir / "批次审核结论.json").exists())

            self._write_r1_reviews(round1_dir)
            run_bridge(
                ["apply-p2-qc", "--episode-dir", work_dir, "--batch", "批次01", "--round", "1", "--inspector-agent", "aistudio-gemini", "--json"],
                expect_code=1,
            )

            # 3. Round 1 valid dual-export + real qc-prep + real remedy-prep
            res_r1 = json.loads(
                run_bridge(["apply-p2-qc", "--episode-dir", work_dir, "--batch", "批次01", "--round", "1", "--json"]).stdout
            )
            self.assertTrue(res_r1["passed"])
            qc_fp_r1 = flow_work / "qc_review" / "qc_result.json"
            qc_doc = json.loads(qc_fp_r1.read_text(encoding="utf-8"))
            self.assertEqual(len(qc_doc["items"]), 7)  # 镜08_首 terminal omitted
            audit_doc = json.loads((batch_dir / "批次审核结论.json").read_text(encoding="utf-8"))
            self.assertEqual(audit_doc["units"]["镜07_首"]["status"], "需补救")
            self.assertRegex(audit_doc["units"]["镜01_首"]["prompt_sha256"], r"^[0-9A-F]{64}$")
            self.assertTrue((batch_dir / "remedy_flow_jobs.json").is_file())

            run_cli([FLOW_RUNNER, "qc-prep", "--work-dir", flow_work, "--apply-qc-result", qc_fp_r1])
            self.assertTrue((batch_dir / "镜01_首" / "初始.png").is_file())
            self.assertTrue((batch_dir / "镜01_首" / "result.json").is_file())

            run_cli([BATCH_OPS, "remedy-prep", "--batch-dir", batch_dir, "--review-json", batch_dir / "批次审核结论.json"])
            self.assertTrue((batch_dir / "镜07_首" / "补救" / "完整提示词.txt").is_file())
            self.assertTrue((batch_dir / "remedy_jobs.json").is_file())

            # 4. Terminal-only fallback extraction allowed in R1 (extracts 镜08_首 only, never 镜07_首)
            fb_r1 = json.loads(run_bridge(["extract-fallback", "--episode-dir", work_dir, "--batch", "批次01", "--json"]).stdout)
            self.assertEqual(fb_r1["unit_ids"], ["镜08_首"])
            self.assertEqual(fb_r1["skipped_pending_remedy_units"], ["镜07_首"])

            # 5. Real Round 2 via remedy_flow_jobs.json + cross-round reason collision + PASS & FALLBACK
            flow_r2 = batch_dir / "_flow_work_remedy"
            run_cli(
                [
                    FLOW_RUNNER,
                    "plan",
                    "--adapter",
                    "video-recreation-p2",
                    "--jobs-file",
                    batch_dir / "remedy_flow_jobs.json",
                    "--work-dir",
                    flow_r2,
                    "--ledger-path",
                    tmp / "ledger_r2.json",
                ]
            )
            plan2 = json.loads((flow_r2 / "flow_image_plan.json").read_text(encoding="utf-8"))
            j2 = plan2["jobs"][0]
            j2_id = str(j2.get("job_id") or j2.get("id") or j2.get("unit_id"))
            j2_out = str(j2.get("out_file") or (batch_dir / "镜07_首" / "补救" / "补救.png"))
            cands2 = [
                {"index": idx, "local_path": str(make_png(flow_r2 / "candidates" / j2_id / f"cand_{idx}.png", (40 * idx, 90, 60), f"R2_C{idx}")), "media_id": f"m2_{idx}"}
                for idx in range(1, 5)
            ]
            (flow_r2 / "flow_image_state.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "flow_project_id": "test_proj",
                        "jobs": {
                            j2_id: {
                                "status": "DONE",
                                "model": "nano2",
                                "count": 4,
                                "selected_index": 2,
                                "candidates": cands2,
                                "pick_grid": str(make_png(flow_r2 / "grids" / f"{j2_id}_grid.png", (80, 90, 70), "R2_GRID")),
                                "out_file": j2_out,
                                "sha256": "0" * 64,
                                "media_id": "m2_2",
                                "same_image": False,
                                "commit_note": "ok",
                            }
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            pack_r2 = json.loads(
                run_bridge(["pack-p2-qc", "--episode-dir", work_dir, "--batch", "批次01", "--round", "2", "--json"]).stdout
            )
            self.assertEqual(pack_r2["total_units"], 1)

            round2_dir = work_dir / "_ext_handoff" / "p2_qc" / "批次01" / "round2"
            # Cross-round reason collision blocked
            (round2_dir / "page_01_review.json").write_text(
                json.dumps(
                    {
                        "schema_version": "4.9",
                        "batch_id": "批次01",
                        "round": 2,
                        "page_index": 1,
                        "inspector_agent": "gemini-desktop",
                        "units": [{"unit_id": "镜07_首", "verdict": "PASS", "pick_index": 2, "chosen_source": "REMEDY", "reason": R1_REASONS["镜01_首"]}],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            run_bridge(["apply-p2-qc", "--episode-dir", work_dir, "--batch", "批次01", "--round", "2", "--json"], expect_code=1)

            # Valid Round 2 PASS -> real qc-prep writes 补救/补救.png
            (round2_dir / "page_01_review.json").write_text(
                json.dumps(
                    {
                        "schema_version": "4.9",
                        "batch_id": "批次01",
                        "round": 2,
                        "page_index": 1,
                        "inspector_agent": "gemini-desktop",
                        "units": [
                            {
                                "unit_id": "镜07_首",
                                "verdict": "PASS",
                                "pick_index": 2,
                                "chosen_source": "REMEDY",
                                "reason": "补救轮候选二中林舒抬手指向柜台的五指自然清晰，木桌透视与暖光侧照完全复原",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            res_r2_pass = json.loads(
                run_bridge(["apply-p2-qc", "--episode-dir", work_dir, "--batch", "批次01", "--round", "2", "--json"]).stdout
            )
            self.assertTrue(res_r2_pass["passed"])
            run_cli([FLOW_RUNNER, "qc-prep", "--work-dir", flow_r2, "--apply-qc-result", flow_r2 / "qc_review" / "qc_result.json"])
            self.assertTrue((batch_dir / "镜07_首" / "补救" / "补救.png").is_file())

            # Round 2 FALLBACK_REQUIRED preserves R1 5-slot remedy_prompt
            (round2_dir / "page_01_review.json").write_text(
                json.dumps(
                    {
                        "schema_version": "4.9",
                        "batch_id": "批次01",
                        "round": 2,
                        "page_index": 1,
                        "inspector_agent": "gemini-desktop",
                        "units": [
                            {
                                "unit_id": "镜07_首",
                                "verdict": "FALLBACK_REQUIRED",
                                "pick_index": None,
                                "chosen_source": "REMEDY",
                                "reason": "补救轮四张候选在老茶馆柜台近景中仍反复出现手腕扭折与人脸漂移，需转 AGY 救急",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            run_bridge(["apply-p2-qc", "--episode-dir", work_dir, "--batch", "批次01", "--round", "2", "--json"])
            fb_r2 = json.loads(run_bridge(["extract-fallback", "--episode-dir", work_dir, "--batch", "批次01", "--json"]).stdout)
            fb_doc = json.loads(Path(fb_r2["fallback_jobs_file"]).read_text(encoding="utf-8"))
            fb_map = {j["unit_id"]: j for j in fb_doc["jobs"]}
            self.assertEqual(set(fb_map.keys()), {"镜07_首", "镜08_首"})
            self.assertIn("1) Shot & Framing", fb_map["镜07_首"]["remedy_prompt"])

    def test_two_stage_lock_blocks_premature_remedy_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ext_b3_lock_") as td:
            env = self._setup_batch(Path(td), include_terminal=False)
            work_dir = env["work_dir"]
            round1_dir = work_dir / "_ext_handoff" / "p2_qc" / "批次01" / "round1"
            self._write_r1_reviews(round1_dir, include_terminal=False)
            run_bridge(["apply-p2-qc", "--episode-dir", work_dir, "--batch", "批次01", "--round", "1", "--json"])
            run_bridge(["extract-fallback", "--episode-dir", work_dir, "--batch", "批次01", "--json"], expect_code=1)


class TestPilotNonInvasiveRegression(unittest.TestCase):
    """Non-invasive regression on real pilot_v46_p1p2 asserting zero _ext_handoff pollution."""

    def test_pilot_zero_pollution_pack_and_lint(self) -> None:
        if not PILOT_EP.is_dir():
            self.skipTest("pilot_v46_p1p2 not present in workspace")
        pilot_handoff = PILOT_EP / "_ext_handoff"
        self.assertFalse(pilot_handoff.exists(), "pilot_v46_p1p2 already polluted before test")

        with tempfile.TemporaryDirectory(prefix="ext_pilot_") as td:
            out_dir = Path(td) / "pilot_out"
            st = json.loads(run_bridge(["status", "--episode-dir", PILOT_EP, "--out-dir", out_dir, "--json"]).stdout)
            self.assertEqual(st["episode"], "第01集")
            run_bridge(["pack-w2", "--episode-dir", PILOT_EP, "--out-dir", out_dir, "--force", "--json"])
            run_bridge(["pack-w3", "--episode-dir", PILOT_EP, "--out-dir", out_dir, "--force", "--json"])
            r_val = json.loads(run_bridge(["validate-p1", "--episode-dir", PILOT_EP, "--out-dir", out_dir, "--json"], expect_code=1).stdout)
            codes = {i["code"] for i in r_val["issues"]}
            self.assertTrue({"IMAGE2_CHARACTER_FORBIDDEN", "MULTI_CHAR_MUST_USE_COMPOSITE", "LATENTSYNC_FORBIDDEN"}.issubset(codes))
            run_bridge(["pack-p1-audit", "--episode-dir", PILOT_EP, "--out-dir", out_dir, "--force", "--json"])
            if (PILOT_EP / "生成批次" / "批次03" / "jobs.json").is_file():
                r_p2 = json.loads(
                    run_bridge(["pack-p2-qc", "--episode-dir", PILOT_EP, "--batch", "批次03", "--out-dir", out_dir, "--json"]).stdout
                )
                self.assertGreaterEqual(r_p2["total_pages"], 1)

        self.assertFalse(pilot_handoff.exists(), "pilot_v46_p1p2 must remain 100% clean")


if __name__ == "__main__":
    unittest.main()
