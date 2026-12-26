#!/usr/bin/env python3
"""Offline contract tests for anime-pipeline S1->S6 handoff, S5->S6 upload_receipt.json
integrity checks, and ADR-0004 Colab release static invariants (0 network / 0 GPU).
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parents[1]
WORKSPACE_ROOT = TOOLS_DIR.parent

UPLOAD_SCRIPT = WORKSPACE_ROOT / ".agents" / "skills" / "anime-s5-drive-upload" / "scripts" / "upload_to_gdrive.py"
STATUS_SCRIPT = WORKSPACE_ROOT / ".agents" / "skills" / "anime-pipeline" / "scripts" / "pipeline_status.py"
S6_RUN_PS1 = WORKSPACE_ROOT / ".agents" / "skills" / "anime-s6-colab-video" / "scripts" / "run_colab_cli.ps1"
S6_PRECACHE_PS1 = WORKSPACE_ROOT / ".agents" / "skills" / "anime-s6-colab-video" / "scripts" / "precache_colab_cli.ps1"


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_mock_series_project(root: Path) -> tuple[Path, Path]:
    """Create a minimal S1-S4 complete project ready for S5 upload receipt validation."""
    (root / "00_项目策划与设定总纲.md").write_text("# 总纲\n", encoding="utf-8")
    (root / "完整合集_1集剧本总稿.md").write_text("# 总稿\n", encoding="utf-8")

    series_dir = root / "动画制作"
    refs_dir = series_dir / "refs"
    ep_dir = series_dir / "ep01"
    sb_dir = ep_dir / "storyboards"
    prompts_dir = ep_dir / "prompts"
    jobs_dir = ep_dir / "h3_jobs"
    for d in (refs_dir, sb_dir, prompts_dir, jobs_dir):
        d.mkdir(parents=True, exist_ok=True)

    ref_img = refs_dir / "char_hero_a.png"
    ref_img.write_bytes(b"\x89PNG\r\n\x1a\nmock-char-v1")
    sb_img = sb_dir / "故事板_S01.png"
    sb_img.write_bytes(b"\x89PNG\r\n\x1a\nmock-sb-v1")
    (prompts_dir / "2_视频_S01.txt").write_text("mock jimeng prompt", encoding="utf-8")
    (ep_dir / "即梦画布制作总控索引.md").write_text("# index\n", encoding="utf-8")
    (ep_dir / "episode.json").write_text(json.dumps({"episode": "ep01", "parts": ["S01"]}), encoding="utf-8")
    (series_dir / "series.json").write_text(
        json.dumps(
            {
                "series": "mock_series",
                "characters": [{"name": "示例主角A", "ref": "refs/char_hero_a.png"}],
                "scenes": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    (jobs_dir / "S01_api.json").write_text("{}", encoding="utf-8")
    (jobs_dir / "S01_h3_prompt.txt").write_text("<Picture 1> mock h3 prompt", encoding="utf-8")
    manifest = {
        "episode": "ep01",
        "jobs": [
            {
                "part": "S01",
                "api_file": "S01_api.json",
                "prompt_file": "S01_h3_prompt.txt",
                "ref_images": [
                    {"tag": "<Picture 1>", "name": "示例主角A", "src_rel": "refs/char_hero_a.png"},
                    {"tag": "<Picture 2>", "name": "故事板", "src_rel": "ep01/storyboards/故事板_S01.png"},
                ],
                "ref_audios": [],
                "missing_files": [],
            }
        ],
    }
    (jobs_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return root, series_dir


def _write_valid_receipt(upload_mod, series_dir: Path, episode: str = "ep01", drive_dir: str = "ai_anime/mock") -> Path:
    _, selected, req_map = upload_mod.collect_required_files(series_dir, episode, [])
    manifest_sha, assets_fp, local_items = upload_mod.compute_fingerprints(series_dir, episode, req_map)
    verified = [
        {
            "rel_path": item["rel_path"],
            "local_size": item["local_size"],
            "remote_size": item["local_size"],
            "sha256": item["sha256"],
        }
        for item in local_items
    ]
    receipt = {
        "schema": "anime-drive-upload/v1",
        "status": "ok",
        "uploaded_at": "2026-12-06T00:00:00Z",
        "remote": "gdrive:",
        "drive_series_dir": drive_dir,
        "drive_full_path": f"gdrive:{drive_dir}",
        "episode": episode,
        "parts": [str(j.get("part")) for j in selected],
        "upload_mode": "series-sync",
        "manifest_sha256": manifest_sha,
        "assets_fingerprint": assets_fp,
        "verified_files_count": len(verified),
        "verified_total_bytes": sum(v["local_size"] for v in verified),
        "verified_files": verified,
        "model_cache": {"path": "gdrive:models/minimax_h3", "checked": False, "ready": False},
        "notebook_params": {
            "SERIES_DIR": f"/content/drive/MyDrive/{drive_dir}",
            "EPISODE": episode,
            "USE_EXISTING_MANIFEST": True,
        },
    }
    receipt_path = series_dir / episode / "h3_jobs" / "upload_receipt.json"
    receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    return receipt_path


class TestS5ToS6HandoffContract(unittest.TestCase):
    def test_upload_receipt_offline_validation_and_stale_detection(self) -> None:
        upload_mod = _load_mod("_test_upload_to_gdrive", UPLOAD_SCRIPT)
        with tempfile.TemporaryDirectory() as td:
            _, series_dir = _build_mock_series_project(Path(td))

            # 1) Missing receipt -> exit 2, valid=False
            p_miss = subprocess.run(
                [sys.executable, "-B", str(UPLOAD_SCRIPT), str(series_dir), "ep01", "--check-receipt", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(p_miss.returncode, 2)
            self.assertFalse(json.loads(p_miss.stdout)["valid"])

            # 2) Valid receipt -> exit 0, valid=True
            _write_valid_receipt(upload_mod, series_dir, "ep01", "ai_anime/mock_series")
            p_ok = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(UPLOAD_SCRIPT),
                    str(series_dir),
                    "ep01",
                    "--check-receipt",
                    "--drive-dir",
                    "ai_anime/mock_series",
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
            ok_data = json.loads(p_ok.stdout)
            self.assertTrue(ok_data["valid"])
            self.assertEqual(ok_data["drive_series_dir"], "ai_anime/mock_series")

            # 3) Mismatched drive-dir -> exit 2
            p_dir = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(UPLOAD_SCRIPT),
                    str(series_dir),
                    "ep01",
                    "--check-receipt",
                    "--drive-dir",
                    "ai_anime/other_dir",
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(p_dir.returncode, 2)
            self.assertFalse(json.loads(p_dir.stdout)["valid"])

            # 4) Mutate referenced image -> stale detection triggers
            (series_dir / "refs" / "char_hero_a.png").write_bytes(b"\x89PNG\r\n\x1a\nmock-char-v2-modified")
            p_stale = subprocess.run(
                [sys.executable, "-B", str(UPLOAD_SCRIPT), str(series_dir), "ep01", "--check-receipt", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(p_stale.returncode, 2)
            stale_data = json.loads(p_stale.stdout)
            self.assertFalse(stale_data["valid"])
            self.assertTrue(any("char_hero_a.png" in r for r in stale_data["reasons"]))

    def test_pipeline_status_tracks_s1_to_s6_and_stale_receipt(self) -> None:
        upload_mod = _load_mod("_test_upload_to_gdrive_2", UPLOAD_SCRIPT)
        with tempfile.TemporaryDirectory() as td:
            root, series_dir = _build_mock_series_project(Path(td))

            # Before S5 receipt -> recommends anime-s5-drive-upload
            r1 = subprocess.run(
                [sys.executable, "-B", str(STATUS_SCRIPT), str(root), "--episode", "ep01", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            d1 = json.loads(r1.stdout)
            self.assertTrue(d1["steps"]["s1_script"]["done"])
            self.assertTrue(d1["steps"]["s2_character"]["done"])
            self.assertTrue(d1["steps"]["s3_storyboard_jimeng"]["done"])
            self.assertTrue(d1["steps"]["s4_jimeng_to_h3"]["done"])
            self.assertFalse(d1["steps"]["s5_drive_upload"]["done"])
            self.assertEqual(d1["recommended_next"], "anime-s5-drive-upload")

            # After valid S5 receipt -> recommends anime-s6-colab-video
            _write_valid_receipt(upload_mod, series_dir, "ep01", "ai_anime/mock_series")
            r2 = subprocess.run(
                [sys.executable, "-B", str(STATUS_SCRIPT), str(root), "--episode", "ep01", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            d2 = json.loads(r2.stdout)
            self.assertTrue(d2["steps"]["s5_drive_upload"]["done"])
            self.assertFalse(d2["steps"]["s5_drive_upload"]["stale"])
            self.assertEqual(d2["recommended_next"], "anime-s6-colab-video")

            # Mutate asset -> receipt turns stale, forces re-run of anime-s5-drive-upload
            (series_dir / "ep01" / "storyboards" / "故事板_S01.png").write_bytes(b"\x89PNG\r\n\x1a\nmock-sb-v2")
            r3 = subprocess.run(
                [sys.executable, "-B", str(STATUS_SCRIPT), str(root), "--episode", "ep01", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            d3 = json.loads(r3.stdout)
            self.assertFalse(d3["steps"]["s5_drive_upload"]["done"])
            self.assertTrue(d3["steps"]["s5_drive_upload"]["stale"])
            self.assertEqual(d3["recommended_next"], "anime-s5-drive-upload")

    def test_colab_schedulers_enforce_adr0004_release_invariants(self) -> None:
        ps1_targets = [S6_RUN_PS1, S6_PRECACHE_PS1]
        ws_h3_run = WORKSPACE_ROOT / ".agents" / "skills" / "h3-chupian" / "scripts" / "run_colab_cli.ps1"
        ws_h3_pre = WORKSPACE_ROOT / ".agents" / "skills" / "h3-chupian" / "scripts" / "precache_colab_cli.ps1"
        if ws_h3_run.is_file():
            ps1_targets.append(ws_h3_run)
        if ws_h3_pre.is_file():
            ps1_targets.append(ws_h3_pre)

        for ps1 in ps1_targets:
            self.assertTrue(ps1.is_file(), f"Missing Colab scheduler: {ps1}")
            text = ps1.read_text(encoding="utf-8")
            self.assertIn("finally", text, f"ADR-0004 missing try/finally in {ps1}")
            self.assertIn("/tmp/rclone.conf", text, f"ADR-0004 missing rclone.conf cleanup in {ps1}")
            self.assertIn("colab stop", text, f"ADR-0004 missing colab stop release in {ps1}")


if __name__ == "__main__":
    unittest.main()
