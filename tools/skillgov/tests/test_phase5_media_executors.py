"""Phase 5 + Phase 5b + Phase 5c（04_media_executors + 01_remake_0agy 双流派全激活）离线治理与契约回归测试。

100% 离线、零网络、零积分、零本机 GPU 调用，且严格校验不污染生产 .compiled / impact_receipts。
覆盖：
1. manju.executors.flow.{image,video,bgm}、manju.executors.colab.audio 与 manju.0agy.profile_16x9_to_16x9 全部激活，
   全树达成 active=28 / legacy_mapped=0 / placeholder=0；
2. 31 个标准语义锚点（Phase 5 19 个 + Phase 5b flow-image-runner 9 个 + Phase 5c profile_16x9 3 个）一对一命中独立实质正文块；
3. 非 AST 显式动态边（flow_image_runner / flow_runner -> worker、colab-notebook-cells -> .ipynb）100% 可解析；
4. ADR-0002 / ADR-0004 锁定继承与云端配音禁本地 GPU / 强释卡不变式静态校验；
5. skillctl context 分页闭包对 Flow 生图/生视频 / BGM 配乐 / Colab 配音翻译 / 16:9→16:9 横屏复刻的精准召回与零串台。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import skill_index as sidx
from skillgov.code_tree import analyze_scoped_impact, build_context_closure, load_code_tree
from skillgov.graph import SkillGraph
from skillgov.loader import GLOBAL_CONFIG_ROOT, GOV_DIR, WORKSPACE_ROOT


def _snapshot_prod_files() -> dict[str, tuple[bool, int, bytes]]:
    targets = [
        WORKSPACE_ROOT / "tools" / "skillgov" / ".state" / "impact_receipts.json",
        GOV_DIR / ".compiled" / "skill_headers.json",
        GOV_DIR / ".compiled" / "adr_locks.json",
        GOV_DIR / ".compiled" / "code_tree.json",
    ]
    snap: dict[str, tuple[bool, int, bytes]] = {}
    for p in targets:
        if p.is_file():
            st = p.stat()
            snap[str(p)] = (True, st.st_mtime_ns, p.read_bytes())
        else:
            snap[str(p)] = (False, 0, b"")
    return snap


class TestPhase5MediaExecutors(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._prod_snap_before = _snapshot_prod_files()
        cls.tree = load_code_tree()
        cls.sg = SkillGraph()

    @classmethod
    def tearDownClass(cls) -> None:
        snap_after = _snapshot_prod_files()
        for k, before_val in cls._prod_snap_before.items():
            if snap_after.get(k) != before_val:
                raise AssertionError(f"运行 test_phase5_media_executors.py 污染了生产文件: {k}")

    def test_node_status_distribution_after_phase5(self) -> None:
        nodes = self.tree["nodes"]
        self.assertEqual(len(nodes), 36)

        # Phase 5 + Phase 6（含独立配音引擎 voice-dubbing-studio 4 节点、双管家总控台、动漫 B3 解耦 Flow 与字幕零标点核心契约）全域节点均已激活
        for nid in (
            "manju.core.subtitle_contract",
            "manju.kids_anime.b3_flow_video",
            "manju.executors.flow.image",
            "manju.executors.flow.video",
            "manju.executors.flow.bgm",
            "manju.executors.flow.cockpit",
            "manju.executors.dubbing.cast",
            "manju.executors.dubbing.synth",
            "manju.executors.dubbing.lipsync",
            "manju.executors.dubbing.deliver",
            "manju.executors.colab.audio",
            "manju.0agy.profile_16x9_to_16x9",
            "manju.governance.chief_steward",
        ):
            self.assertEqual(nodes[nid]["status"], "active", f"{nid} 应为 active")

        # 全树统计：active=35 / legacy_mapped=0 / placeholder=0，零缺文件/零缺锚点/零未解析动态边
        counts: dict[str, int] = {}
        for nd in nodes.values():
            st = nd["status"]
            counts[st] = counts.get(st, 0) + 1
        self.assertEqual(counts, {"active": 36})
        self.assertEqual(self.tree.get("missing_files") or [], [])
        self.assertEqual(self.tree.get("missing_anchors") or [], [])
        self.assertEqual(self.tree.get("unresolved_dynamic_edges") or [], [])

    def test_phase5_semantic_anchors_unique_and_nonempty(self) -> None:
        expected_map = {
            "flow-image-runner": [
                "redlines",
                "script_architecture",
                "doctor",
                "plan_and_dry_run",
                "run_4x",
                "qc_prep",
                "cli_params",
                "schedule_wave",
                "exit_codes",
            ],
            "flow-video-runner": [
                "redlines",
                "project_setup",
                "plan_and_dry_run",
                "wave_run",
                "upscale_1080p",
                "exit_codes",
                "handoff_p4a",
                "cli_params",
                "troubleshooting",
            ],
            "flow-music-bgm": [
                "redlines",
                "fmusic_cli",
                "serial_generate",
                "bgm_manifest",
                "davinci_mix_ref",
            ],
            "colab-video-translate": [
                "redlines",
                "translate_pipeline",
                "zero_ssh_infra",
            ],
            "voice-dubbing-studio": [
                "redlines",
                "quick_start",
                "stage_cast_synth",
                "stage_lipsync_qc",
                "stage_delivery",
                "adapters",
                "notebook_cells",
                "troubleshooting",
                "lipsync_flow_190ms",
                "delivery_contract",
            ],
            "video-recreation-ext-collab": [
                "profile_16x9_p1",
                "profile_16x9_p2",
                "profile_16x9_p4",
            ],
            "anime-b3-flow-video": [
                "redlines",
                "split_and_stage",
                "flow_run_and_qc",
                "format_card",
            ],
        }
        total = 0
        for sk_name, anchors in expected_map.items():
            sk_dir = sidx.skill_dir(sk_name)
            idx = sidx.load(sk_dir)
            chunks = idx.get("chunks") or []
            seen_chunk_ids: set[str] = set()
            for anc in anchors:
                total += 1
                hits = [c for c in chunks if anc in (c.get("anchors") or [])]
                self.assertEqual(len(hits), 1, f"{sk_name}#{anc} 应精确命中 1 个块，实际={len(hits)}")
                c = hits[0]
                self.assertNotIn(
                    c["id"],
                    seen_chunk_ids,
                    f"{sk_name}#{anc} 与其他锚点重叠落在同一块 {c['id']}",
                )
                seen_chunk_ids.add(c["id"])
                lines, a, b = sidx.locate(sk_dir, c)
                body = [ln for ln in lines[a:b] if ln.strip() and not ln.strip().startswith(("<!--", "#"))]
                self.assertGreaterEqual(
                    len(body),
                    2,
                    f"{sk_name}#{anc} ({c['id']}) 应包含实质正文行，当前仅 {len(body)} 行",
                )
        self.assertEqual(total, 43)

    def test_phase5_dynamic_edges_resolved(self) -> None:
        flow_image = self.tree["nodes"]["manju.executors.flow.image"]
        fi_edges = flow_image.get("dynamic_edges") or []
        self.assertTrue(
            any(
                e["src"].endswith("flow_image_runner.py")
                and e["dst"].endswith("flow_video_worker.py")
                and e["kind"] == "subprocess_daemon_worker"
                and e["resolved"] is True
                for e in fi_edges
            ),
            f"缺少已解析的 flow_image_runner -> flow_video_worker 动态边: {fi_edges}",
        )
        self.assertTrue(
            any(
                e["src"].endswith("flow_image_runner.py")
                and e["dst"].endswith("flow_session_worker.py")
                and e["kind"] == "subprocess_ipc_worker"
                and e["resolved"] is True
                for e in fi_edges
            ),
            f"缺少已解析的 flow_image_runner -> flow_session_worker 动态边: {fi_edges}",
        )

        self.assertTrue(
            any(
                e["src"].endswith("flow_traffic_guard.py")
                and e["dst"] == "global:plugins/quota-cockpit/sidecars/cockpit/flow_quota/constants.py"
                and e["kind"] == "readonly_telemetry_consumer"
                and e["resolved"] is True
                for e in fi_edges
            ),
            f"缺少已解析的 flow_traffic_guard -> quota-cockpit 动态边: {fi_edges}",
        )

        flow_video = self.tree["nodes"]["manju.executors.flow.video"]
        fv_edges = flow_video.get("dynamic_edges") or []
        self.assertTrue(
            any(
                e["src"].endswith("flow_runner.py")
                and e["dst"].endswith("flow_video_worker.py")
                and e["kind"] == "subprocess_daemon_worker"
                and e["resolved"] is True
                for e in fv_edges
            ),
            f"缺少已解析的 flow_runner -> flow_video_worker 动态边: {fv_edges}",
        )
        self.assertTrue(
            any(
                e["src"].endswith("flow_traffic_guard.py")
                and e["dst"] == "global:plugins/quota-cockpit/sidecars/cockpit/flow_quota/report.py"
                and e["kind"] == "readonly_telemetry_consumer"
                and e["resolved"] is True
                for e in fv_edges
            ),
            f"缺少已解析的 flow_traffic_guard -> quota-cockpit report 动态边: {fv_edges}",
        )
        self.assertIn(
            "governance/contracts/flow-video.yaml",
            flow_video.get("consumed_handoffs") or [],
            "manju.executors.flow.video 应消费公开解耦契约 governance/contracts/flow-video.yaml",
        )

        b3_flow = self.tree["nodes"]["manju.kids_anime.b3_flow_video"]
        b3_edges = b3_flow.get("dynamic_edges") or []
        self.assertTrue(
            any(
                e["src"].endswith("anime_s3_adapter.py")
                and e["dst"].endswith("flow_runner.py")
                and e["kind"] == "handoff_contract_cli"
                and e["resolved"] is True
                for e in b3_edges
            ),
            f"缺少已解析的 anime_s3_adapter -> flow_runner 动态边: {b3_edges}",
        )
        self.assertIn(
            "governance/contracts/flow-video.yaml",
            b3_flow.get("consumed_handoffs") or [],
            "manju.kids_anime.b3_flow_video 应消费公开解耦契约 governance/contracts/flow-video.yaml",
        )

        dub_synth = self.tree["nodes"]["manju.executors.dubbing.synth"]
        ds_edges = dub_synth.get("dynamic_edges") or []
        self.assertTrue(
            any(
                e["src"].endswith("colab-engines-and-notebooks.md")
                and e["dst"].endswith("colab_h200_voice_dubbing.ipynb")
                and e["kind"] == "notebook_template_ref"
                and e["resolved"] is True
                for e in ds_edges
            ),
            f"缺少已解析的 colab-engines-and-notebooks -> ipynb 动态边: {ds_edges}",
        )

    def test_adr0011_voice_dubbing_studio_invariants_preserved(self) -> None:
        adr4 = self.sg.adr_map.get("ADR-0004")
        self.assertIsNotNone(adr4)
        self.assertEqual(adr4.get("status"), "superseded")

        adr = self.sg.adr_map.get("ADR-0011")
        self.assertIsNotNone(adr)
        self.assertEqual(adr.get("status"), "accepted")
        self.assertEqual(adr.get("supersedes"), "ADR-0004")
        locked_files = set((adr.get("locks") or {}).get("files") or [])
        self.assertIn(".agents/skills/voice-dubbing-studio/SKILL.md", locked_files)
        self.assertIn(".agents/skills/colab-ssh-rclone/SKILL.md", locked_files)

        # dubbing.synth 与 colab.audio 节点自动继承 ADR-0011 决策锁
        for nid in ("manju.executors.dubbing.synth", "manju.executors.colab.audio"):
            nd = self.tree["nodes"][nid]
            hit_adr_ids = [
                (a["id"] if isinstance(a, dict) else str(a))
                for a in (nd.get("hit_adrs") or [])
            ]
            self.assertIn("ADR-0011", hit_adr_ids, f"{nid} 应继承 ADR-0011")

        # colab-video-translate 显式保留云端禁本地 GPU 与 finally 强释卡红线
        cvt_text = (WORKSPACE_ROOT / ".agents/skills/colab-video-translate/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("默认禁走本地 GPU 声音复刻", cvt_text)
        self.assertIn("colab-av stop --all", cvt_text)

        # Notebook 资源文件已合并至 voice-dubbing-studio 且可正常解析为合法 JSON
        nb_path = WORKSPACE_ROOT / ".agents/skills/voice-dubbing-studio/resources/colab_h200_voice_dubbing.ipynb"
        nb_data = json.loads(nb_path.read_text(encoding="utf-8"))
        self.assertIn("cells", nb_data)
        self.assertGreaterEqual(len(nb_data["cells"]), 4)

        # ADR-0006（supersedes ADR-0002）状态保持 accepted 且 manju.executors.flow.image 自动继承该决策锁
        adr2 = self.sg.adr_map.get("ADR-0002")
        self.assertIsNotNone(adr2)
        self.assertEqual(adr2.get("status"), "superseded")
        adr6 = self.sg.adr_map.get("ADR-0006")
        self.assertIsNotNone(adr6)
        self.assertEqual(adr6.get("status"), "accepted")
        self.assertEqual(adr6.get("supersedes"), "ADR-0002")
        fi_node = self.tree["nodes"]["manju.executors.flow.image"]
        fi_adrs = [
            (a["id"] if isinstance(a, dict) else str(a))
            for a in (fi_node.get("hit_adrs") or [])
        ]
        self.assertIn("ADR-0006", fi_adrs)

    def test_context_closure_recall_for_phase5_executors(self) -> None:
        cases = [
            ("Flow 4x 生图 2K 4K 放大 接触表", "manju.executors.flow.image", ("manju.executors.libtv.", "manju.kids_anime.")),
            ("flow 生视频 P4-0 1080p 超分", "manju.executors.flow.video", ()),
            ("BGM 自动配乐 fmusic 4轨 Stems", "manju.executors.flow.bgm", ()),
            ("quota-cockpit 右侧flow 生图日池 nano3", "manju.executors.flow.cockpit", ("manju.executors.libtv.", "manju.kids_anime.")),
            ("Colab 视频翻译 rclone 强释卡", "manju.executors.colab.audio", ()),
            ("零拉伸配音 口型对齐 valley_aligner Flow 190ms", "manju.executors.dubbing.lipsync", ("manju.executors.libtv.", "manju.kids_anime.")),
            ("第一集配音返修 盲听html 线性混音 stem_mixer", "manju.executors.dubbing.deliver", ("manju.executors.libtv.", "manju.kids_anime.")),
            ("16:9复刻16:9 historical_16x9 横屏复刻", "manju.0agy.profile_16x9_to_16x9", ("manju.executors.libtv.", "manju.kids_anime.")),
            ("分叉点3 动漫Flow出片 即梦转Omni flow_video_adapter", "manju.kids_anime.b3_flow_video", ("manju.executors.libtv.", "manju.0agy.")),
        ]
        for query, expected_node, forbidden_prefixes in cases:
            res = build_context_closure(query, page=1, budget_bytes=12000)
            matched_ids = [
                (n["id"] if isinstance(n, dict) else str(n))
                for n in (res.get("matched_nodes") or [])
            ]
            self.assertIn(
                expected_node,
                matched_ids,
                f"查询 {query!r} 未召回期望节点 {expected_node}，实际={matched_ids}",
            )
            for pref in forbidden_prefixes:
                self.assertFalse(
                    any(mid.startswith(pref) for mid in matched_ids),
                    f"查询 {query!r} 不应串台到 {pref}*，实际={matched_ids}",
                )
            self.assertIn("rendered_text", res)
            self.assertGreater(len(res["rendered_text"]), 200)

    def test_flow_guard_and_quota_cockpit_linkage_and_parity(self) -> None:
        # 1. scoped_param / rule / skill / file:symbol 影响分析均须自动亮出 quota-cockpit 联动边
        imp_param = analyze_scoped_impact("flow.image.quota_pools", record_receipt=False)
        self.assertEqual(imp_param["kind"], "scoped_param")
        self.assertIn("manju.executors.flow.image", imp_param["owner_nodes"])
        self.assertIn("manju.executors.flow.cockpit", imp_param["owner_nodes"])
        self.assertTrue(
            any("quota-cockpit" in e.get("dst", "") for e in imp_param.get("dynamic_edges") or []),
            "flow.image.quota_pools 影响分析必须包含 quota-cockpit 动态边",
        )
        for tgt in (
            "flow-image-runner",
            ".agents/rules/flow-image-generation.md",
            ".agents/skills/video-recreation/scripts/flow_traffic_guard.py:image_quota_pool",
        ):
            imp = analyze_scoped_impact(tgt, record_receipt=False)
            self.assertTrue(
                any("quota-cockpit" in e.get("dst", "") for e in imp.get("dynamic_edges") or []),
                f"skillctl impact {tgt!r} 必须自动提示 quota-cockpit 联动边",
            )

        # 2. 当本机已安装 quota-cockpit 时，强校验模型别名、日池 ID 与 Ultra 本地安全上限零漂移
        cockpit_const_path = (
            GLOBAL_CONFIG_ROOT
            / "plugins"
            / "quota-cockpit"
            / "sidecars"
            / "cockpit"
            / "flow_quota"
            / "constants.py"
        )
        if not cockpit_const_path.is_file():
            self.skipTest(f"未安装全局 quota-cockpit 插件: {cockpit_const_path}")

        guard_path = WORKSPACE_ROOT / ".agents/skills/video-recreation/scripts/flow_traffic_guard.py"
        spec_g = importlib.util.spec_from_file_location("_test_parity_ftg", guard_path)
        assert spec_g and spec_g.loader
        ftg = importlib.util.module_from_spec(spec_g)
        scripts_dir = str(guard_path.parent)
        added_scripts = scripts_dir not in sys.path
        if added_scripts:
            sys.path.insert(0, scripts_dir)
        sys.modules[spec_g.name] = ftg
        try:
            spec_g.loader.exec_module(ftg)
        finally:
            sys.modules.pop(spec_g.name, None)
            if added_scripts and scripts_dir in sys.path:
                sys.path.remove(scripts_dir)

        spec_c = importlib.util.spec_from_file_location("_test_parity_qc_const", cockpit_const_path)
        assert spec_c and spec_c.loader
        qcc = importlib.util.module_from_spec(spec_c)
        sys.modules[spec_c.name] = qcc
        try:
            spec_c.loader.exec_module(qcc)
        finally:
            sys.modules.pop(spec_c.name, None)

        for alias, expected_model in ftg._IMAGE_MODEL_ALIASES.items():
            self.assertEqual(
                qcc.canonical_model_id(alias),
                expected_model,
                f"quota-cockpit 缺少或错配 Flow 生图模型别名: {alias!r} -> {expected_model!r}",
            )

        for model in ("", "nano3", "nano2", "nano2-lite", "nano-pro"):
            self.assertEqual(
                qcc.infer_image_quota_pool("image_t2i", model),
                ftg.image_quota_pool("image_t2i", model),
                f"生图模型 {model!r} 的 quota_pool 映射在 flow_traffic_guard 与 quota-cockpit 之间漂移",
            )
        for scale in ("2k", "4k"):
            self.assertEqual(
                qcc.infer_image_quota_pool("image_upscale", "", scale),
                ftg.image_quota_pool("image_upscale", "", scale),
                f"放大档位 {scale!r} 的 quota_pool 映射在 flow_traffic_guard 与 quota-cockpit 之间漂移",
            )

        tp = ftg.TrafficPolicy()
        expected_ultra_caps = {
            "nano3_1k": tp.image_nano3_daily_cap,
            "nano_pro": tp.image_pro_daily_cap,
            "nano2_shared": tp.image_nano2_shared_daily_cap,
            "image_upscale_2k": tp.image_upscale_2k_daily_cap,
            "image_upscale_4k": tp.image_upscale_4k_daily_cap,
        }
        cockpit_ultra_pools = {p["id"]: p for p in qcc.IMAGE_QUOTA_POOLS_BY_TIER["ultra"]}
        self.assertEqual(
            set(cockpit_ultra_pools.keys()),
            set(expected_ultra_caps.keys()),
            "quota-cockpit Ultra 生图日池集合与 flow_traffic_guard 不一致",
        )
        for pid, cap in expected_ultra_caps.items():
            self.assertEqual(
                cockpit_ultra_pools[pid]["safe_cap"],
                cap,
                f"日池 {pid!r} 的本地安全上限漂移: guard={cap}, cockpit={cockpit_ultra_pools[pid]['safe_cap']}",
            )


if __name__ == "__main__":
    unittest.main()
