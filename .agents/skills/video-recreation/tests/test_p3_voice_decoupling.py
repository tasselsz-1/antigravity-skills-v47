"""ADR-0011 回归测试：第三棒 check-delivery / phase3-verify 的 --voice-mode decoupled|legacy 解耦开关。"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import v41_batch_guards as guards  # noqa: E402


def _build_minimal_p3_project(project_root: Path, ep: str = "第01集") -> dict[str, Path]:
    """搭建满足除声线外其余八项静态硬门禁的最小离线项目夹具。"""
    ep_dir = project_root / "分集" / ep
    work_dir = project_root / "中间文件" / "在制工作区" / ep
    analysis_dir = project_root / "中间文件" / "原片分析" / ep
    record_dir = project_root / "中间文件" / "索引与制作记录"
    master_dir = project_root / "中间文件" / "提示词维护" / "视频提示词" / ep
    char_dir = ep_dir / "人物"
    voice_dir = ep_dir / "声线"
    kf_dir = ep_dir / "首尾及关键帧"
    raw_seg_dir = ep_dir / "原视频段落"

    for d in (ep_dir, work_dir, analysis_dir, record_dir, master_dir, char_dir, voice_dir, kf_dir, raw_seg_dir):
        d.mkdir(parents=True, exist_ok=True)

    # 1. 人物双白底图（1 名出镜角色）
    (char_dir / "角色01_张三_肖像.png").write_bytes(b"PNG_PORTRAIT")
    (char_dir / "角色01_张三_主体.png").write_bytes(b"PNG_SUBJECT")

    # 3. 视频提示词 + 主稿 SHA 一致
    prompt_body = "# 第01集 视频提示词\n\n## 第01段\n正常分镜内容，无待填占位符。\n"
    (ep_dir / f"{ep}_视频提示词.md").write_text(prompt_body, encoding="utf-8")
    (master_dir / "当前主稿.md").write_text(prompt_body, encoding="utf-8")

    # 4 & 6. cuts.csv + 首帧 + 原视频段落
    (analysis_dir / "cuts.csv").write_text(
        "segment,shot,start_sec,end_sec,need_tail_frame\n第01段,镜头01,0.0,4.0,false\n",
        encoding="utf-8",
    )
    (kf_dir / "第01段_镜头01_首帧.png").write_bytes(b"PNG_FIRST_FRAME")
    (raw_seg_dir / "第01段.mp4").write_bytes(b"MP4_RAW_SEG")

    # 5, 7, 8, 9. 分镜头脚本 / 字幕时间轴 / 台词生成表 / 导演脚本
    (ep_dir / f"{ep}_分镜头脚本.xlsx").write_bytes(b"XLSX_STORYBOARD")
    (ep_dir / f"{ep}_字幕时间轴.csv").write_text("index,start,end,text\n1,00:00:00,00:00:02,测试台词\n", encoding="utf-8")
    (ep_dir / f"{ep}_台词生成表.xlsx").write_bytes(b"XLSX_DIALOGUE")
    (ep_dir / f"{ep}_台词生成表.csv").write_text("line_id,speaker,text\nL01,张三,测试台词\n", encoding="utf-8")
    (ep_dir / f"{ep}_剧本故事梗概与逐镜导演脚本.md").write_text(
        "# 剧本故事梗概与逐镜导演脚本\n\n" + ("完整导演脚本正文内容。" * 15) + "\n",
        encoding="utf-8",
    )

    return {
        "ep_dir": ep_dir,
        "voice_dir": voice_dir,
        "record_dir": record_dir,
        "audit_json": record_dir / "交付自查状态" / f"{ep}_第三棒静态九项核验.json",
    }


class TestP3VoiceDecoupling(unittest.TestCase):
    def test_cli_help_exposes_voice_mode_default_decoupled(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS_DIR / "batch_ops.py"), "check-delivery", "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("--voice-mode", proc.stdout)
        self.assertIn("decoupled", proc.stdout)
        self.assertIn("legacy", proc.stdout)

    def test_decoupled_default_passes_without_voice_dir_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = _build_minimal_p3_project(root)
            probe_calls: list[Path] = []

            def _fake_probe_wav(p: Path) -> dict:
                probe_calls.append(p)
                return {"compliant": False}

            args = argparse.Namespace(project_dir=str(root), project_root="", episode="第01集")
            buf = io.StringIO()
            with redirect_stdout(buf):
                guards.run_phase3_verify_v41(
                    args,
                    probe_wav_fn=_fake_probe_wav,
                    check_white_bg_fn=lambda _p: {"compliant": True},
                    is_char_fn=lambda _it, _u: False,
                    is_scene_fn=lambda _it, _u: False,
                    norm_flat_fn=lambda t, _u, _it: t,
                )

            self.assertEqual(probe_calls, [], "decoupled 模式不应强制探针检测声线目录")
            report = json.loads(paths["audit_json"].read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "PHASE3_VERIFY_OK")
            self.assertEqual(report["voice_mode"], "decoupled")
            self.assertTrue(report["all_nine_deliverables_passed"])
            self.assertTrue(report["deliverable_checks"]["2_声线目录_双音色2至3秒_48k单声道PCM"])
            self.assertEqual(report["voice_audit"]["voice_mode"], "decoupled")
            self.assertEqual(report["voice_audit"]["status"], "DECOUPLED_TO_DUBBING_STUDIO")
            self.assertEqual(report["voice_audit"]["owner_skill"], "voice-dubbing-studio")
            self.assertEqual(report["voice_audit"]["contract"], "governance/contracts/voice-dubbing.yaml")

    def test_legacy_mode_fails_when_voice_artifacts_missing_and_passes_when_complete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = _build_minimal_p3_project(root)

            # 1) 缺声线文件与批准清单时，--voice-mode legacy 必须严格阻断（exit 2）
            args_legacy = argparse.Namespace(
                project_dir=str(root),
                project_root="",
                episode="第01集",
                voice_mode="legacy",
            )
            with redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    guards.run_phase3_verify_v41(
                        args_legacy,
                        probe_wav_fn=lambda _p: {"compliant": True, "sha256": "unused"},
                        check_white_bg_fn=lambda _p: {"compliant": True},
                        is_char_fn=lambda _it, _u: False,
                        is_scene_fn=lambda _it, _u: False,
                        norm_flat_fn=lambda t, _u, _it: t,
                    )
            self.assertEqual(cm.exception.code, 2)
            fail_report = json.loads(paths["audit_json"].read_text(encoding="utf-8"))
            self.assertEqual(fail_report["status"], "PHASE3_VERIFY_FAILED")
            self.assertEqual(fail_report["voice_mode"], "legacy")
            self.assertFalse(fail_report["deliverable_checks"]["2_声线目录_双音色2至3秒_48k单声道PCM"])
            self.assertEqual(fail_report["voice_audit"]["status"], "LEGACY_VOICE_AUDIT_FAILED")
            self.assertTrue(fail_report["voice_audit"]["approved_sha_mismatches"])

            # 2) 补齐双音色 WAV 与 SHA-256 批准清单后，--voice-mode legacy 必须全绿放行
            speak_wav = paths["voice_dir"] / "角色01_张三_说话.wav"
            inner_wav = paths["voice_dir"] / "角色01_张三_心声.wav"
            speak_bytes = b"RIFF_SPEAK_48K_PCM16"
            inner_bytes = b"RIFF_INNER_48K_PCM16"
            speak_wav.write_bytes(speak_bytes)
            inner_wav.write_bytes(inner_bytes)
            speak_sha = hashlib.sha256(speak_bytes).hexdigest()
            inner_sha = hashlib.sha256(inner_bytes).hexdigest()

            (paths["record_dir"] / "声线母本批准清单.json").write_text(
                json.dumps(
                    {
                        "approved_voice_refs": [
                            {"speaker": "角色01_张三", "voice_mode": "说话", "approved_sha256": speak_sha},
                            {"speaker": "角色01_张三", "voice_mode": "心声", "approved_sha256": inner_sha},
                        ]
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            def _ok_probe(p: Path) -> dict:
                return {"compliant": True, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}

            with redirect_stdout(io.StringIO()):
                guards.run_phase3_verify_v41(
                    args_legacy,
                    probe_wav_fn=_ok_probe,
                    check_white_bg_fn=lambda _p: {"compliant": True},
                    is_char_fn=lambda _it, _u: False,
                    is_scene_fn=lambda _it, _u: False,
                    norm_flat_fn=lambda t, _u, _it: t,
                )

            ok_report = json.loads(paths["audit_json"].read_text(encoding="utf-8"))
            self.assertEqual(ok_report["status"], "PHASE3_VERIFY_OK")
            self.assertEqual(ok_report["voice_mode"], "legacy")
            self.assertTrue(ok_report["deliverable_checks"]["2_声线目录_双音色2至3秒_48k单声道PCM"])
            self.assertEqual(ok_report["voice_audit"]["status"], "LEGACY_VOICE_AUDIT_OK")
            self.assertEqual(ok_report["voice_audit"]["wav_count"], 2)
            self.assertEqual(ok_report["voice_audit"]["missing_role_voices"], [])
            self.assertEqual(ok_report["voice_audit"]["approved_sha_mismatches"], [])


if __name__ == "__main__":
    unittest.main()
