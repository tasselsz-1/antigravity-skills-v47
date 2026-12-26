"""C13 三层分流矩阵（sop/channels.yaml）一致性校验与 channel_routing 渲染单测。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import sop_autofix as autofix  # noqa: E402
import sop_lint as lint  # noqa: E402

REGISTRY = {
    "states": ["P3_DELIVERY_VERIFY", "ALL_DONE"],
    "stages": [{"id": "P3", "enters_on": ["P3_DELIVERY_VERIFY"]}, {"id": "P4", "enters_on": ["ALL_DONE"]}],
    "skills": [{"id": "video-recreation-p3", "path": ".agents/skills/video-recreation-p3", "role": "stage_owner", "scope": "sop"}],
}


def _channels(**lane_over):
    lane = {
        "id": "P3", "stage": "P3", "states": ["P3_DELIVERY_VERIFY"], "skill": "video-recreation-p3",
        "program": "batch_ops.py check-delivery", "llm": {"standard": "api", "ext": "api"},
        "alt": ["codex"], "forbid": [],
    }
    lane.update(lane_over)
    return {
        "channels": {"program": {"label": "程序"}, "api": {"label": "api"}, "codex": {"label": "codex"}},
        "modes": {"standard": {"label": "标准"}, "ext": {"label": "外协"}},
        "lanes": [lane],
    }


class TestC13Channels(unittest.TestCase):
    def _run(self, channels):
        tmp = Path(tempfile.mkdtemp())
        ctx = lint.LintContext(
            workspace_root=tmp, sop_dir=tmp / "sop", global_skills_dir=tmp, release_dir=None, as_of=date(2026, 12, 3),
            registry=REGISTRY, models={}, facts={}, deprecated={}, channels=channels,
        )
        lint.check_c13_channels(ctx)
        return [f for f in ctx.findings if f.code == "C13"]

    def test_valid_matrix_only_warns_uncovered_state(self):
        found = self._run(_channels())
        self.assertEqual([f for f in found if f.severity == "error"], [])
        self.assertTrue(any("ALL_DONE" in f.message for f in found if f.severity == "warning"))

    def test_unknown_channel_state_and_forbid_conflict_are_errors(self):
        found = self._run(_channels(llm={"standard": "codex", "ext": "nope"}, forbid=["codex"], states=["BOGUS"]))
        msgs = " | ".join(f.message for f in found if f.severity == "error")
        self.assertIn("nope", msgs)
        self.assertIn("BOGUS", msgs)
        self.assertIn("forbid", msgs)

    def test_bad_image_backend_is_error(self):
        found = self._run(_channels(image_backend=["flow", "midjourney"]))
        self.assertTrue(any("image_backend" in f.message for f in found if f.severity == "error"))

    def test_render_is_deterministic(self):
        md = Path(tempfile.mkdtemp()) / "x.md"
        a = autofix.render_auto_block("channel_routing", md, md.parent, REGISTRY, {}, {}, _channels())
        b = autofix.render_auto_block("channel_routing", md, md.parent, REGISTRY, {}, {}, _channels())
        self.assertEqual(a, b)
        self.assertIn("三层分流矩阵", a)
        self.assertIn("`api`", a)

    def test_empty_channels_skips(self):
        self.assertEqual(self._run({}), [])


if __name__ == "__main__":
    unittest.main()
