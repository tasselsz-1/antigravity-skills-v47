"""Offline regression tests for Gen-2/deprecated archiving and runtime_core decoupling."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parents[2]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from ext_collab import ext_bridge, runtime_core, worker_dispatch
from ext_collab.common import resolve_episode_paths
from ext_collab.ext_desk import Desk, DeskError, DeskOptions


class LegacyArchiveAndRuntimeCoreTests(unittest.TestCase):
    def _subcommands(self) -> set[str]:
        parser = ext_bridge.build_parser()
        for action in parser._actions:
            if getattr(action, "dest", None) == "command":
                return set(action.choices.keys())
        raise AssertionError("ext_bridge parser missing subcommands")

    def test_ext_bridge_excludes_archived_gen2_and_retired_commands(self) -> None:
        cmds = self._subcommands()
        archived = {
            "autopilot",
            "autopilot-repair",
            "chrome-login",
            "doctor-chrome",
            "chrome-close",
            "doctor-gemini-relay",
        }
        self.assertTrue(cmds.isdisjoint(archived), f"Archived commands leaked into CLI: {cmds & archived}")

    def test_ext_bridge_keeps_gen1_pack_gen3_v2_p2_and_active_doctors(self) -> None:
        cmds = self._subcommands()
        required = {
            # Core & live doctors
            "status",
            "doctor-openai",
            "doctor-secondary",
            "doctor-api",
            "desk",
            # Gen-1 manual packing (explicitly kept)
            "pack-w2",
            "pack-w3",
            "pack-p1-audit",
            "validate-p1",
            "merge-p1-audit",
            "build-w4",
            # Gen-3 historical dual-profile V2
            "hist-cut",
            "hist-run",
            "hist-patch",
            "video-eye",
            "hist-ab-split",
            "hist-ab-preview",
            "hist-qc-frames",
            "hist-qc-video",
            "hist-qc-batch",
            # P2 Autopilot & QC
            "p2-enqueue",
            "p2-ledger-sync",
            "p2-autopilot-status",
            "run-p2-qc",
            "pack-p2-qc",
            "apply-p2-qc",
            "extract-fallback",
        }
        missing = required - cmds
        self.assertEqual(missing, set(), f"Missing active commands: {sorted(missing)}")

    def test_desk_fails_closed_for_archived_gen2_actions_and_retired_backends(self) -> None:
        with self.assertRaises(DeskError) as relay_err:
            DeskOptions().with_public_overrides({"qc_backend": "gemini_relay"})
        self.assertEqual(relay_err.exception.code, "DEPRECATED")

        with self.assertRaises(DeskError) as chrome_err:
            DeskOptions().with_public_overrides({"qc_backend": "chrome_gemini"})
        self.assertEqual(chrome_err.exception.code, "LEGACY_ARCHIVED")

        opts = DeskOptions().with_public_overrides({"qc_backend": "openai_api"})
        self.assertEqual(opts.qc_backend, "openai_api")

        with tempfile.TemporaryDirectory() as tmp:
            paths = resolve_episode_paths(project_dir=tmp, episode="第01集")
            desk = Desk(paths, "desk_token_0123456789_ABCDEFGHIJKLMN", opts)
            with self.assertRaises(DeskError) as adv_err:
                desk.advance()
            self.assertEqual(adv_err.exception.status, 410)
            self.assertEqual(adv_err.exception.code, "LEGACY_ARCHIVED")

            with self.assertRaises(DeskError) as rep_err:
                desk.start_repair("ms_01")
            self.assertEqual(rep_err.exception.status, 410)
            self.assertEqual(rep_err.exception.code, "LEGACY_ARCHIVED")

    def test_worker_dispatch_retires_gemini_relay_and_keeps_gpt_api(self) -> None:
        self.assertIn("gpt-api", worker_dispatch._WORKERS)
        self.assertNotIn("gemini-relay", worker_dispatch._WORKERS)
        self.assertFalse(hasattr(worker_dispatch, "dispatch_gemini_relay"))
        self.assertTrue(callable(worker_dispatch.dispatch_gpt_api))

    def test_runtime_core_exports_workspace_guard(self) -> None:
        pilot_paths = resolve_episode_paths(project_dir=runtime_core.PILOT, episode="第01集")
        with self.assertRaises(runtime_core.AutopilotStop) as stop_err:
            runtime_core._check_workspace(pilot_paths)
        self.assertEqual(stop_err.exception.code, "READ_ONLY_PILOT")


if __name__ == "__main__":
    unittest.main()
