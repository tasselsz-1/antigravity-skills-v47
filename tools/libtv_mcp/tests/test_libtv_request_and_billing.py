"""Offline unit tests for LibTV aspect resolution, CLI/MCP isomorphism, and billing-safe WAL ledger.

100% mocked transport: ZERO network calls, ZERO external libtv CLI executions, ZERO credits spent.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_PRIMARY_SCHEMAS_DIR = REPO_ROOT / "tools" / "libtv_mcp" / "schemas"
OFFLINE_SCHEMAS_DIR = (
    _PRIMARY_SCHEMAS_DIR
    if _PRIMARY_SCHEMAS_DIR.is_dir()
    else (REPO_ROOT / ".agent-tasks" / "libtv-cli-mcp" / "schemas")
)
RUNNER_SCRIPT = REPO_ROOT / ".agents" / "skills" / "libtv-video-runner" / "scripts" / "libtv_runner.py"

from tools.libtv_mcp import (  # noqa: E402
    CLICallError,
    CLIResult,
    DownloadError,
    LibTVClient,
    LibTVError,
    SchemaValidationError,
    SingleFlightLock,
    SingleFlightLockError,
    SubmissionLedger,
)
from tools.libtv_mcp import server as mcp_server  # noqa: E402


def _load_runner_module():
    spec = importlib.util.spec_from_file_location("_test_libtv_runner", RUNNER_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _validate_mcp_args_against_schema(tool_name: str, args: Mapping[str, Any]) -> None:
    """Strictly validate MCP tool args against server.TOOLS inputSchema (incl. additionalProperties: False)."""
    tool = next((t for t in mcp_server.TOOLS if t["name"] == tool_name), None)
    assert tool is not None, f"MCP tool {tool_name!r} not found in server.TOOLS"
    schema = tool["inputSchema"]
    props = schema.get("properties") or {}
    for req in schema.get("required") or []:
        assert req in args, f"Missing required arg {req!r} for {tool_name}"
    if schema.get("additionalProperties") is False:
        unknown = sorted(set(args.keys()) - set(props.keys()))
        assert not unknown, f"MCP tool {tool_name!r} schema rejects unknown args: {unknown}"


class MockLibTVTransport:
    """100% offline mock transport recording every CLI call and enforcing SingleFlightLock on --run."""

    def __init__(self, lock_path: Path) -> None:
        self.lock = SingleFlightLock(lock_path=lock_path)
        self.calls: list[dict[str, Any]] = []
        self._guard = threading.Lock()
        self._seq = 0
        self.remote_nodes: dict[tuple[str, str], dict[str, Any]] = {}
        self.run_sleep_sec: float = 0.0
        self.run_exception: Exception | None = None
        self.get_node_exception: Exception | None = None
        self.download_exception: Exception | None = None
        self.download_payload_bytes: bytes = b"FAKE_MP4_HEADER_" + (b"0" * 2048)

    def _next_id(self, prefix: str) -> str:
        with self._guard:
            self._seq += 1
            return f"{prefix}_{self._seq:04d}"

    def count_ops(self, op_prefix: tuple[str, ...]) -> int:
        with self._guard:
            n = len(op_prefix)
            return sum(1 for c in self.calls if tuple(c["args"][:n]) == op_prefix)

    def count_node_creates(self) -> int:
        with self._guard:
            return sum(1 for c in self.calls if c["args"][:1] == ["node"] and "create" in c["args"])

    def count_exclusive(self) -> int:
        with self._guard:
            return sum(1 for c in self.calls if c["exclusive"])

    def _record(self, kind: str, args: Sequence[str], exclusive: bool = False) -> None:
        with self._guard:
            self.calls.append({"kind": kind, "args": [str(a) for a in args], "exclusive": exclusive})

    def run_raw(self, args: Sequence[str], **kwargs: Any) -> CLIResult:
        del kwargs
        argv = [str(a) for a in args]
        self._record("run_raw", argv, exclusive=False)
        if argv[:1] == ["download"]:
            if self.download_exception is not None:
                raise self.download_exception
            nid = argv[argv.index("-n") + 1]
            out_dir = Path(argv[argv.index("-o") + 1])
            out_dir.mkdir(parents=True, exist_ok=True)
            out_p = out_dir / f"{nid}.mp4"
            out_p.write_bytes(self.download_payload_bytes)
            return CLIResult(argv=["libtv", *argv], returncode=0, stdout=str(out_p), stderr="", elapsed_sec=0.01)
        raise AssertionError(f"Unexpected run_raw call: {argv}")

    def run_json(self, args: Sequence[str], **kwargs: Any) -> tuple[Any, CLIResult]:
        del kwargs
        argv = [str(a) for a in args]
        self._record("run_json", argv, exclusive=False)
        res = CLIResult(argv=["libtv", *argv], returncode=0, stdout="{}", stderr="", elapsed_sec=0.01)

        if argv[:2] == ["account", "info"]:
            return {"activeAccount": {"memberAccount": {"effective": False}}}, res
        if argv[:2] == ["project", "list"]:
            return {"projectMetaList": []}, res
        if argv[:2] == ["project", "create"]:
            pid = self._next_id("proj")
            return {"projectMeta": {"uuid": pid, "name": argv[2]}}, res
        if argv[:1] == ["upload"]:
            nid = self._next_id("up")
            return {"nodeKey": nid, "mediaKind": "image", "cdnUrl": f"https://mock/{nid}"}, res
        if argv[:1] == ["node"] and "create" in argv:
            pid = argv[argv.index("-p") + 1]
            nid = self._next_id("vnode")
            with self._guard:
                self.remote_nodes[(pid, nid)] = {"nodeKey": nid, "status": "created", "data": {"status": "created"}}
            return {"nodeKey": nid, "id": nid}, res
        if argv[:1] == ["node"] and len(argv) >= 4 and argv[2] == "-p":
            if self.get_node_exception is not None:
                raise self.get_node_exception
            nid, pid = argv[1], argv[3]
            with self._guard:
                payload = self.remote_nodes.get((pid, nid))
            if payload is None:
                return {"nodeKey": nid, "status": "unknown"}, res
            return dict(payload), res
        raise AssertionError(f"Unexpected run_json call in offline test: {argv}")

    def run_exclusive_json(
        self,
        args: Sequence[str],
        *,
        lock_meta: Mapping[str, Any] | None = None,
        timeout_sec: float | None = None,
        lock_wait_sec: float = 0.0,
        env_extra: Mapping[str, str] | None = None,
    ) -> tuple[Any, CLIResult]:
        del timeout_sec, env_extra
        argv = [str(a) for a in args]
        with self.lock.acquire(meta=lock_meta, wait_sec=lock_wait_sec):
            self._record("run_exclusive_json", argv, exclusive=True)
            if self.run_sleep_sec > 0:
                time.sleep(self.run_sleep_sec)
            if self.run_exception is not None:
                raise self.run_exception
            pid = argv[argv.index("-p") + 1]
            nid = argv[1]
            tid = self._next_id("task")
            with self._guard:
                self.remote_nodes[(pid, nid)] = {
                    "nodeKey": nid,
                    "status": "completed",
                    "data": {"status": "completed", "taskId": tid},
                }
            res = CLIResult(argv=["libtv", *argv], returncode=0, stdout="{}", stderr="", elapsed_sec=0.01)
            return {"taskId": tid, "status": "completed"}, res


def _create_dummy_media(base: Path) -> tuple[Path, Path]:
    img = base / "ref_char.png"
    # Minimal valid 1x1 PNG bytes
    img.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    vid = base / "ref_clip.mp4"
    vid.write_bytes(b"\x00\x00\x00\x18ftypmp42" + (b"\x00" * 1024))
    return img, vid


def _create_v47_project(
    base: Path,
    *,
    project_aspect: str | None = "9:16",
    manifest_aspect: str | None = None,
    segment_aspect: str | None = None,
) -> tuple[Path, Path, Path]:
    proj_root = base / "proj_v47"
    work_dir = proj_root / "中间文件" / "在制工作区" / "第01集"
    work_dir.mkdir(parents=True, exist_ok=True)
    if project_aspect:
        reg_dir = proj_root / "全局设定"
        reg_dir.mkdir(parents=True, exist_ok=True)
        (reg_dir / "全剧世界观与角色注册表.json").write_text(
            json.dumps({"aspect_ratio": project_aspect}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    img, _ = _create_dummy_media(work_dir)
    seg_obj: dict[str, Any] = {
        "segment": "segment_01",
        "model_route": "Seedance 2.0",
        "engine_channel": "seedance",
        "input_paradigm": "mixed2video",
        "gen_duration_sec": 5,
        "raw_body": "镜头缓缓推进，人物回眸微笑，参考 @图片1。",
        "multimodal_ingredients_list": [str(img)],
    }
    if segment_aspect is not None:
        seg_obj["aspect_ratio"] = segment_aspect
    manifest_data: dict[str, Any] = {
        "episode": "第01集",
        "project_root": str(proj_root),
        "placeholders_check": {"ready_for_push": True},
        "segments": [seg_obj],
    }
    if manifest_aspect is not None:
        manifest_data["aspect_ratio"] = manifest_aspect
    mpath = work_dir / "第三棒_视频推流投喂总表.json"
    mpath.write_text(json.dumps(manifest_data, ensure_ascii=False, indent=2), encoding="utf-8")
    return proj_root, work_dir, mpath


class TestLibTVRequestAndBilling(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.cache_dir = self.tmp / "empty_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.libtv_dir = self.tmp / "libtv_home"
        self.libtv_dir.mkdir(parents=True, exist_ok=True)
        self.transport = MockLibTVTransport(lock_path=self.libtv_dir / "mcp_run.lock")
        self.client = LibTVClient(
            transport=self.transport,
            libtv_dir=self.libtv_dir,
            schema_cache_dir=self.cache_dir,
            offline_schema_dir=OFFLINE_SCHEMAS_DIR,
        )
        self.runner = _load_runner_module()

    def tearDown(self) -> None:
        self._td.cleanup()

    # ------------------------------------------------------------------
    # 1. Five-level aspect priority & 100% CLI vs MCP isomorphism
    # ------------------------------------------------------------------
    def test_01_aspect_priority_and_cli_mcp_isomorphism(self) -> None:
        # Case A: V4.7 manifest missing aspect + project preference 9:16 -> 9:16
        _, work_a, manifest_a = _create_v47_project(self.tmp / "case_a", project_aspect="9:16", manifest_aspect=None)
        res_a = self.client.generate_episode_segment(
            None, "segment_01", delivery_manifest=manifest_a, model="Wan 3.0 Prime", dry_run=True
        )
        self.assertEqual(res_a["effective_aspect"], "9:16")
        self.assertEqual(res_a["effective_settings"]["ratio"], "9:16")
        self.assertEqual(len(self.transport.calls), 0)

        # Case B: V4.7 manifest explicit 16:9 overrides project preference 9:16
        _, _, manifest_b = _create_v47_project(self.tmp / "case_b", project_aspect="9:16", manifest_aspect="16:9")
        res_b = self.client.generate_episode_segment(
            None, "segment_01", delivery_manifest=manifest_b, model="Wan 3.0 Prime", dry_run=True
        )
        self.assertEqual(res_b["effective_aspect"], "16:9")
        self.assertEqual(res_b["aspect_resolution"]["source"], "manifest_explicit")

        # Case B2: Per-segment explicit aspect overrides manifest-level explicit aspect
        _, _, manifest_b2 = _create_v47_project(
            self.tmp / "case_b2", project_aspect="16:9", manifest_aspect="16:9", segment_aspect="9:16"
        )
        res_b2 = self.client.generate_episode_segment(
            None, "segment_01", delivery_manifest=manifest_b2, model="Wan 3.0 Prime", dry_run=True
        )
        self.assertEqual(res_b2["effective_aspect"], "9:16")

        # Case C: --aspect 9:16 overrides manifest explicit 16:9
        res_c = self.client.generate_episode_segment(
            None, "segment_01", delivery_manifest=manifest_b, model="Wan 3.0 Prime",
            shortcut_aspect="9:16", dry_run=True
        )
        self.assertEqual(res_c["effective_aspect"], "9:16")
        self.assertEqual(res_c["aspect_resolution"]["source"], "shortcut_aspect")

        # Case D: --set ratio=16:9 / MCP settings.ratio overrides --aspect 9:16 WITH ASPECT_OVERRIDE_CONFLICT
        cli_parser = self.runner.build_parser()
        cli_args = cli_parser.parse_args([
            "batch", "--delivery-manifest", str(manifest_b), "--segments", "segment_01",
            "--model", "Wan 3.0 Prime", "--mode", "mixed2video",
            "--aspect", "9:16", "--set", "ratio=16:9", "--resolution", "720p", "--dry-run", "--json",
        ])
        cli_out, cli_rc = self.runner.cmd_batch(self.client, cli_args)
        self.assertEqual(cli_rc, 0)
        cli_seg = cli_out["results"][0]

        mcp_args = {
            "delivery_manifest": str(manifest_b),
            "segment_id": "segment_01",
            "model": "Wan 3.0 Prime",
            "mode": "mixed2video",
            "aspect": "9:16",
            "resolution": "720P",  # case-insensitive normalization parity check (P1-02)
            "settings": {"ratio": "16:9"},
            "project_preference": "9:16",
            "ledger_path": str(self.tmp / "mcp_ledger.jsonl"),
            "force": False,
            "resume_legacy": False,
            "dry_run": True,
        }
        _validate_mcp_args_against_schema("libtv_generate_episode_segment", mcp_args)
        rpc_resp = mcp_server.handle_json_rpc(
            self.client,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "libtv_generate_episode_segment", "arguments": mcp_args}},
        )
        self.assertIsNotNone(rpc_resp)
        assert rpc_resp is not None and "result" in rpc_resp
        self.assertFalse(rpc_resp["result"].get("isError", False), rpc_resp)
        mcp_data = json.loads(rpc_resp["result"]["content"][0]["text"])

        self.assertEqual(mcp_data["effective_aspect"], "16:9")
        self.assertEqual(cli_seg["effective_aspect"], "16:9")
        self.assertTrue(any("ASPECT_OVERRIDE_CONFLICT" in w for w in mcp_data["warnings"]))
        self.assertTrue(any("ASPECT_OVERRIDE_CONFLICT" in w for w in cli_seg["warnings"]))
        # CLI & MCP 100% isomorphic fingerprint and argv_preview (ignoring x/y canvas coords)
        self.assertEqual(cli_seg["request_fingerprint"], mcp_data["request_fingerprint"])
        cli_argv_no_xy = [a for i, a in enumerate(cli_seg["argv_preview"])
                          if a not in ("--x", "--y") and (i == 0 or cli_seg["argv_preview"][i - 1] not in ("--x", "--y"))]
        self.assertEqual(cli_argv_no_xy, mcp_data["argv_preview"])

        # Case E: Single-shot CLI vs MCP parity (all empty -> default 16:9) + TOOLS schema check
        gv_args_cli = cli_parser.parse_args([
            "generate-video", "--prompt", "sunlit forest", "--model", "Wan 3.0 Prime",
            "--mode", "text2video", "--dry-run", "--json",
        ])
        gv_cli_out, gv_rc = self.runner.cmd_generate_video(self.client, gv_args_cli)
        self.assertEqual(gv_rc, 0)
        gv_mcp_args = {
            "prompt": "sunlit forest",
            "model": "Wan 3.0 Prime",
            "mode": "text2video",
            "segment_id": "single_01",
            "ledger_path": str(self.tmp / "single_ledger.jsonl"),
            "dry_run": True,
        }
        _validate_mcp_args_against_schema("libtv_generate_video", gv_mcp_args)
        gv_mcp_resp = mcp_server.handle_json_rpc(
            self.client,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "libtv_generate_video", "arguments": {k: v for k, v in gv_mcp_args.items() if k != "segment_id"}}},
        )
        assert gv_mcp_resp is not None
        gv_mcp_data = json.loads(gv_mcp_resp["result"]["content"][0]["text"])
        self.assertEqual(gv_cli_out["effective_aspect"], "16:9")
        self.assertEqual(gv_cli_out["effective_settings"], gv_mcp_data["effective_settings"])
        self.assertEqual(gv_cli_out["request_fingerprint"], gv_mcp_data["request_fingerprint"])
        self.assertEqual(gv_cli_out["argv_preview"], gv_mcp_data["argv_preview"])

        # Case F: Contradictory ratio keys inside settings -> Fail Fast SchemaValidationError
        with self.assertRaises(SchemaValidationError):
            self.client.generate_video(
                "conflict test",
                model="Wan 3.0 Prime",
                mode_type="text2video",
                settings={"ratio": "16:9", "aspect_ratio": "9:16"},
                dry_run=True,
            )

        # Case G: Equivalent normalized settings (720p vs 720P, explicit default duration vs omitted) -> same fingerprint
        r_norm1 = self.client.generate_video(
            "norm test", model="Wan 3.0 Prime", mode_type="text2video",
            settings={"resolution": "720p"}, dry_run=True,
        )
        r_norm2 = self.client.generate_video(
            "norm test", model="Wan 3.0 Prime", mode_type="text2video",
            settings={"resolution": "720P", "duration": r_norm1["effective_settings"]["duration"]}, dry_run=True,
        )
        self.assertEqual(r_norm1["request_fingerprint"], r_norm2["request_fingerprint"])
        self.assertEqual(len(self.transport.calls), 0)

    # ------------------------------------------------------------------
    # 2. Real offline schemas: adaptive, image defaults, activeWhen, Fail-Fast
    # ------------------------------------------------------------------
    def test_02_real_offline_schemas_multimodal_adaptive_and_fail_fast(self) -> None:
        img, vid = _create_dummy_media(self.tmp)
        _, _, manifest = _create_v47_project(self.tmp / "v47_fail", project_aspect="16:9", manifest_aspect="16:9")

        # 2.1 Unsupported aspect ratio Fail-Fast across video / image / episode_segment
        with self.assertRaises(SchemaValidationError):
            self.client.generate_video(
                "unsupported ratio", model="Wan 3.0 Prime", mode_type="text2video",
                shortcut_aspect="21:9", dry_run=True,
            )
        with self.assertRaises(SchemaValidationError):
            self.client.generate_image(
                "unsupported image ratio", model="Lib Image 2.6 Pro",
                shortcut_aspect="7:5", dry_run=True,
            )
        with self.assertRaises(SchemaValidationError):
            self.client.generate_episode_segment(
                None, "segment_01", delivery_manifest=manifest,
                model="Wan 3.0 Prime", shortcut_aspect="21:9", dry_run=True,
            )

        # 2.2 H3-Highspeed singleImage2video & frames2video (only ["adaptive"])
        res_h3_single = self.client.generate_video(
            "animate hero", model="H3-Highspeed", mode_type="singleImage2video",
            images=[img], dry_run=True,
        )
        self.assertEqual(res_h3_single["effective_aspect"], "adaptive")
        self.assertEqual(res_h3_single["effective_settings"]["ratio"], "adaptive")

        res_h3_frames = self.client.generate_video(
            "interpolate frames", model="H3-Highspeed", mode_type="frames2video",
            images=[img, img], dry_run=True,
        )
        self.assertEqual(res_h3_frames["effective_aspect"], "adaptive")

        # Explicit --aspect adaptive passes; --aspect auto normalizes to adaptive; --aspect 9:16 fails fast
        res_h3_exp = self.client.generate_video(
            "explicit adaptive", model="H3-Highspeed", mode_type="singleImage2video",
            images=[img], shortcut_aspect="adaptive", dry_run=True,
        )
        self.assertEqual(res_h3_exp["effective_aspect"], "adaptive")

        res_h3_auto = self.client.generate_video(
            "auto normalized", model="H3-Highspeed", mode_type="singleImage2video",
            images=[img], shortcut_aspect="auto", dry_run=True,
        )
        self.assertEqual(res_h3_auto["effective_aspect"], "adaptive")

        with self.assertRaises(SchemaValidationError):
            self.client.generate_video(
                "bad explicit ratio", model="H3-Highspeed", mode_type="singleImage2video",
                images=[img], shortcut_aspect="9:16", dry_run=True,
            )

        # Seedance 2.5 videoEdit2video (only ["adaptive"])
        res_sd_edit = self.client.generate_video(
            "edit clip", model="Seedance 2.5", mode_type="videoEdit2video",
            videos=[vid], dry_run=True,
        )
        self.assertEqual(res_sd_edit["effective_aspect"], "adaptive")
        with self.assertRaises(SchemaValidationError):
            self.client.generate_video(
                "edit clip bad ratio", model="Seedance 2.5", mode_type="videoEdit2video",
                videos=[vid], shortcut_aspect="9:16", dry_run=True,
            )

        # 2.3 Kling Image 4.0 preserves native default "1:1" when no aspect specified
        res_kling_img = self.client.generate_image(
            "portrait", model="Kling Image 4.0", dry_run=True,
        )
        self.assertEqual(res_kling_img["effective_aspect"], "1:1")
        self.assertEqual(res_kling_img["effective_settings"]["ratio"], "1:1")

        # 2.4 Lib Image 2.6 Pro output_format="gif" omits inactive ratio when unspecified; fails fast if explicit
        res_gif = self.client.generate_image(
            "animated sticker", model="Lib Image 2.6 Pro",
            settings={"output_format": "gif"}, dry_run=True,
        )
        self.assertNotIn("ratio", res_gif["effective_settings"])
        self.assertFalse(any("ratio=" in tok for tok in res_gif["argv_preview"]))
        with self.assertRaises(SchemaValidationError):
            self.client.generate_image(
                "gif explicit ratio", model="Lib Image 2.6 Pro",
                settings={"output_format": "gif"}, shortcut_aspect="9:16", dry_run=True,
            )

        # 2.5 generate_image CLI vs MCP isomorphism + conflict warning
        cli_parser = self.runner.build_parser()
        gi_cli_args = cli_parser.parse_args([
            "generate-image", "--prompt", "ink landscape", "--model", "Kling Image 4.0",
            "--aspect", "9:16", "--set", "ratio=16:9", "--dry-run", "--json",
        ])
        gi_cli_out, gi_rc = self.runner.cmd_generate_image(self.client, gi_cli_args)
        self.assertEqual(gi_rc, 0)
        gi_mcp_args = {
            "prompt": "ink landscape",
            "model": "Kling Image 4.0",
            "aspect": "9:16",
            "settings": {"ratio": "16:9"},
            "project_preference": "3:4",
            "ledger_path": str(self.tmp / "img_ledger.jsonl"),
            "force": False,
            "resume_legacy": False,
            "dry_run": True,
        }
        _validate_mcp_args_against_schema("libtv_generate_image", gi_mcp_args)
        gi_rpc = mcp_server.handle_json_rpc(
            self.client,
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "libtv_generate_image", "arguments": gi_mcp_args}},
        )
        assert gi_rpc is not None
        gi_mcp_out = json.loads(gi_rpc["result"]["content"][0]["text"])
        self.assertEqual(gi_cli_out["effective_aspect"], "16:9")
        self.assertEqual(gi_cli_out["effective_settings"], gi_mcp_out["effective_settings"])
        self.assertEqual(gi_cli_out["request_fingerprint"], gi_mcp_out["request_fingerprint"])
        self.assertTrue(any("ASPECT_OVERRIDE_CONFLICT" in w for w in gi_cli_out["warnings"]))
        self.assertTrue(any("ASPECT_OVERRIDE_CONFLICT" in w for w in gi_mcp_out["warnings"]))
        self.assertEqual(len(self.transport.calls), 0)

    # ------------------------------------------------------------------
    # 3. Offline dry_run strictly 0 transport calls & stage_only -> live reuse
    # ------------------------------------------------------------------
    def test_03_offline_dry_run_zero_transport_and_stage_only_to_live_reuse(self) -> None:
        # 3.1 Partial offline dir (only video schema) + empty cache -> 0 transport calls on dry_run/models/schema
        partial_dir = self.tmp / "partial_schemas"
        partial_dir.mkdir()
        shutil.copy2(OFFLINE_SCHEMAS_DIR / "wan-3.0-prime.json", partial_dir / "wan-3.0-prime.json")

        empty_cache = self.tmp / "strict_empty_cache"
        empty_cache.mkdir()
        t_strict = MockLibTVTransport(lock_path=self.tmp / "strict.lock")
        c_strict = LibTVClient(
            transport=t_strict,
            libtv_dir=self.tmp / "strict_home",
            schema_cache_dir=empty_cache,
            offline_schema_dir=partial_dir,
        )
        mods = c_strict.list_models(modality=None, offline_only=True)
        self.assertEqual(len(mods), 1)
        sch = c_strict.get_model_schema("Wan 3.0 Prime", modality="video", summarize=True, offline_only=True)
        self.assertEqual(sch["model"]["model_key"], "wanx3.0-prime")
        c_strict.generate_video("dry zero net", model="Wan 3.0 Prime", mode_type="text2video", dry_run=True)
        with self.assertRaises(SchemaValidationError):
            c_strict.generate_video("missing model", model="NonExistent-Model-999", dry_run=True)
        with self.assertRaises(SchemaValidationError):
            c_strict.generate_image("missing modality", model="Lib Image 2.6 Pro", dry_run=True)
        self.assertEqual(len(t_strict.calls), 0, f"Offline dry_run leaked transport calls: {t_strict.calls}")

        # 3.2 stage_only -> 0 run_node calls, persists staged + node_id, then live reuses node_id (0 dup upload/create)
        _, _, manifest = _create_v47_project(self.tmp / "stage_flow", project_aspect="9:16")
        ledger_fp = self.tmp / "stage_ledger.jsonl"
        out_mp4 = self.tmp / "stage_out" / "segment_01.mp4"

        staged = self.client.generate_episode_segment(
            None, "segment_01", delivery_manifest=manifest, model="Wan 3.0 Prime",
            project_name="StageProj", out_file=out_mp4, stage_only=True, ledger_path=ledger_fp,
        )
        self.assertEqual(staged["status"], "staged")
        self.assertEqual(self.transport.count_exclusive(), 0)
        staged_pid = staged["project_id"]
        staged_nid = staged["node_id"]
        self.assertTrue(staged_pid and staged_nid)
        entries = SubmissionLedger(ledger_fp).read_all()
        self.assertEqual(entries[-1]["status"], "staged")
        self.assertEqual(entries[-1]["node_id"], staged_nid)

        uploads_before_live = self.transport.count_ops(("upload",))
        creates_before_live = self.transport.count_node_creates()

        live = self.client.generate_episode_segment(
            None, "segment_01", delivery_manifest=manifest, model="Wan 3.0 Prime",
            project_name="StageProj", out_file=out_mp4, stage_only=False, ledger_path=ledger_fp,
        )
        self.assertEqual(live["status"], "completed")
        self.assertTrue(live["reused_staged_node"])
        self.assertEqual(live["node_id"], staged_nid)
        self.assertEqual(self.transport.count_ops(("upload",)), uploads_before_live)
        self.assertEqual(self.transport.count_node_creates(), creates_before_live)
        self.assertEqual(self.transport.count_exclusive(), 1)
        self.assertTrue(out_mp4.is_file() and out_mp4.stat().st_size > 1024)

    # ------------------------------------------------------------------
    # 4. Pre-submit WAL crash + 4 reconciliation branches + completed-local-missing + batch error safety
    # ------------------------------------------------------------------
    def test_04_pre_submit_wal_crash_and_four_reconciliation_branches(self) -> None:
        ledger_fp = self.tmp / "wal_ledger.jsonl"
        out_mp4 = self.tmp / "wal_out" / "seg_wal.mp4"

        class SimulatedCrash(RuntimeError):
            pass

        # 4.1 Crash strictly AFTER pre_submit WAL append and BEFORE run_node
        def _crash_hook(pre_rec: dict[str, Any]) -> None:
            on_disk = SubmissionLedger(ledger_fp).read_all()
            self.assertEqual(on_disk[-1]["status"], "pre_submit")
            self.assertEqual(on_disk[-1]["node_id"], pre_rec["node_id"])
            self.assertTrue(on_disk[-1]["request_fingerprint"])
            raise SimulatedCrash("simulated crash before run_node")

        with self.assertRaises(SimulatedCrash):
            self.client.generate_video(
                "wal prompt", model="Wan 3.0 Prime", mode_type="text2video",
                project_id="proj_wal", segment_id="segment_01", out_file=out_mp4,
                ledger_path=ledger_fp, pre_submit_hook=_crash_hook,
            )
        self.assertEqual(self.transport.count_exclusive(), 0)
        pre_rec = SubmissionLedger(ledger_fp).read_all()[-1]
        pid, nid = pre_rec["project_id"], pre_rec["node_id"]

        # Branch A: Remote already completed -> 0 run_node, free download + completed appended
        self.transport.remote_nodes[(pid, nid)] = {"nodeKey": nid, "status": "completed", "data": {"status": "completed"}}
        rec_a = self.client.generate_video(
            "wal prompt", model="Wan 3.0 Prime", mode_type="text2video",
            project_id="proj_wal", segment_id="segment_01", out_file=out_mp4,
            ledger_path=ledger_fp,
        )
        self.assertEqual(rec_a["status"], "completed")
        self.assertEqual(self.transport.count_exclusive(), 0)
        self.assertTrue(out_mp4.is_file())

        # Completed record with local MP4 deleted (no --force): free redownload if remote completed, NEVER re-bill
        out_mp4.unlink()
        rec_redl = self.client.generate_video(
            "wal prompt", model="Wan 3.0 Prime", mode_type="text2video",
            project_id="proj_wal", segment_id="segment_01", out_file=out_mp4,
            ledger_path=ledger_fp,
        )
        self.assertEqual(rec_redl["status"], "completed")
        self.assertEqual(self.transport.count_exclusive(), 0)
        self.assertTrue(out_mp4.is_file())

        # Completed record with local MP4 deleted AND remote unreachable -> hard stop, 0 run_node
        out_mp4.unlink()
        self.transport.get_node_exception = CLICallError("network down", code="NET_ERR")
        with self.assertRaises(LibTVError) as cm_unrec:
            self.client.generate_video(
                "wal prompt", model="Wan 3.0 Prime", mode_type="text2video",
                project_id="proj_wal", segment_id="segment_01", out_file=out_mp4,
                ledger_path=ledger_fp,
            )
        self.assertEqual(cm_unrec.exception.code, "REMOTE_STATE_UNKNOWN")
        self.assertEqual(self.transport.count_exclusive(), 0)
        self.transport.get_node_exception = None

        # Branch B: Remote in_flight -> 0 run_node, raises REMOTE_TASK_IN_FLIGHT
        ledger_b = self.tmp / "wal_b.jsonl"
        with self.assertRaises(SimulatedCrash):
            self.client.generate_video(
                "wal branch b", model="Wan 3.0 Prime", mode_type="text2video",
                project_id="proj_b", segment_id="segment_02", out_file=self.tmp / "b.mp4",
                ledger_path=ledger_b, pre_submit_hook=lambda _: (_ for _ in ()).throw(SimulatedCrash()),
            )
        rec_b = SubmissionLedger(ledger_b).read_all()[-1]
        self.transport.remote_nodes[(rec_b["project_id"], rec_b["node_id"])] = {"status": "running", "data": {"status": "processing"}}
        with self.assertRaises(LibTVError) as cm_inf:
            self.client.generate_video(
                "wal branch b", model="Wan 3.0 Prime", mode_type="text2video",
                project_id="proj_b", segment_id="segment_02", out_file=self.tmp / "b.mp4",
                ledger_path=ledger_b,
            )
        self.assertEqual(cm_inf.exception.code, "REMOTE_TASK_IN_FLIGHT")
        self.assertEqual(self.transport.count_exclusive(), 0)

        # Branch C: Timeout without task_id -> submitted_unknown; restart with unknown remote -> REMOTE_STATE_UNKNOWN (0 re-bill)
        ledger_c = self.tmp / "wal_c.jsonl"
        self.transport.run_exception = CLICallError("timed out", code="CLI_TIMEOUT")
        with self.assertRaises(CLICallError) as cm_to:
            self.client.generate_video(
                "wal timeout", model="Wan 3.0 Prime", mode_type="text2video",
                project_id="proj_c", segment_id="segment_03", out_file=self.tmp / "c.mp4",
                ledger_path=ledger_c,
            )
        self.assertTrue(cm_to.exception.details.get("node_id"))
        self.transport.run_exception = None
        last_c = SubmissionLedger(ledger_c).read_all()[-1]
        self.assertEqual(last_c["status"], "submitted_unknown")
        self.transport.remote_nodes[(last_c["project_id"], last_c["node_id"])] = {"status": "mystery_state"}
        calls_before_c = self.transport.count_exclusive()
        with self.assertRaises(LibTVError) as cm_unk:
            self.client.generate_video(
                "wal timeout", model="Wan 3.0 Prime", mode_type="text2video",
                project_id="proj_c", segment_id="segment_03", out_file=self.tmp / "c.mp4",
                ledger_path=ledger_c,
            )
        self.assertEqual(cm_unk.exception.code, "REMOTE_STATE_UNKNOWN")
        self.assertEqual(self.transport.count_exclusive(), calls_before_c)

        # Branch D: Remote explicitly failed -> allowed to resubmit (1 new run_node)
        self.transport.remote_nodes[(last_c["project_id"], last_c["node_id"])] = {"status": "failed", "data": {"status": "failed"}}
        res_d = self.client.generate_video(
            "wal timeout", model="Wan 3.0 Prime", mode_type="text2video",
            project_id="proj_c", segment_id="segment_03", out_file=self.tmp / "c.mp4",
            ledger_path=ledger_c,
        )
        self.assertEqual(res_d["status"], "completed")
        self.assertEqual(self.transport.count_exclusive(), calls_before_c + 1)

        # 4.2 cmd_batch error safety: OSError during download MUST NOT write dirty fingerprintless 'failed' record
        _, _, manifest_err = _create_v47_project(self.tmp / "batch_err", project_aspect="16:9")
        batch_ledger = self.tmp / "batch_err_ledger.jsonl"
        self.transport.download_exception = OSError("disk full")
        cli_parser = self.runner.build_parser()
        b_args = cli_parser.parse_args([
            "batch", "--delivery-manifest", str(manifest_err), "--segments", "segment_01",
            "--model", "Wan 3.0 Prime", "--project-id", "proj_batch_err",
            "--ledger", str(batch_ledger), "--json",
        ])
        b_out, b_rc = self.runner.cmd_batch(self.client, b_args)
        self.transport.download_exception = None
        self.assertEqual(b_rc, 1)
        b_entries = SubmissionLedger(batch_ledger).read_all()
        self.assertEqual(b_entries[-1]["status"], "submitted")
        self.assertTrue(b_entries[-1]["node_id"])
        self.assertEqual(b_out["results"][0]["status"], "submitted")
        self.assertEqual(b_out["results"][0]["node_id"], b_entries[-1]["node_id"])

        # 4.3 Single-shot live call without explicit ledger_path writes default WAL ledger (P0-03)
        single_out = self.tmp / "single_default_wal" / "clip.mp4"
        res_single = self.client.generate_video(
            "single default wal", model="Wan 3.0 Prime", mode_type="text2video",
            project_id="proj_single", out_file=single_out,
        )
        self.assertTrue(res_single.get("ledger_path"))
        self.assertTrue(Path(res_single["ledger_path"]).is_file())

    # ------------------------------------------------------------------
    # 5. Concurrent submission TOCTOU lock prevents double billing
    # ------------------------------------------------------------------
    def test_05_concurrent_submission_toctou_lock_prevents_double_billing(self) -> None:
        ledger_fp = self.tmp / "concurrent_ledger.jsonl"
        out_mp4 = self.tmp / "concurrent_out" / "seg01.mp4"
        self.transport.run_sleep_sec = 0.15

        client_a = LibTVClient(
            transport=self.transport,
            libtv_dir=self.libtv_dir,
            schema_cache_dir=self.cache_dir,
            offline_schema_dir=OFFLINE_SCHEMAS_DIR,
        )
        client_b = LibTVClient(
            transport=self.transport,
            libtv_dir=self.libtv_dir,
            schema_cache_dir=self.cache_dir,
            offline_schema_dir=OFFLINE_SCHEMAS_DIR,
        )
        barrier = threading.Barrier(2)
        outcomes: list[tuple[str, Any]] = []
        out_lock = threading.Lock()

        def _worker(tag: str, cli: LibTVClient) -> None:
            barrier.wait()
            try:
                r = cli.generate_video(
                    "concurrent prompt", model="Wan 3.0 Prime", mode_type="text2video",
                    project_id="proj_conc", segment_id="segment_01", out_file=out_mp4,
                    ledger_path=ledger_fp,
                )
                with out_lock:
                    outcomes.append((tag, r["status"]))
            except Exception as exc:
                with out_lock:
                    outcomes.append((tag, type(exc).__name__))

        t1 = threading.Thread(target=_worker, args=("A", client_a))
        t2 = threading.Thread(target=_worker, args=("B", client_b))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(len(outcomes), 2, f"Workers did not finish cleanly: {outcomes}")
        self.assertEqual(
            self.transport.count_node_creates(),
            1,
            f"TOCTOU created >1 node! outcomes={outcomes}",
        )
        self.assertEqual(
            self.transport.count_exclusive(),
            1,
            f"TOCTOU double-billed run_node! outcomes={outcomes}",
        )
        statuses = {st for _, st in outcomes}
        self.assertIn("completed", statuses)
        self.assertTrue(
            bool(statuses & {"SingleFlightLockError", "skipped", "LibTVError"}),
            f"Unexpected concurrent outcomes: {outcomes}",
        )

    # ------------------------------------------------------------------
    # 6. Composite key bidirectional aspect switch & --resume-legacy verification
    # ------------------------------------------------------------------
    def test_06_composite_key_bidirectional_aspect_switch_and_legacy_resume(self) -> None:
        ledger_fp = self.tmp / "switch_ledger.jsonl"
        base_out = self.tmp / "switch_out" / "segment_01.mp4"

        # Step 1: 16:9 live -> completed at segment_01.mp4 (1 bill)
        r_16_9 = self.client.generate_video(
            "switch scene", model="Wan 3.0 Prime", mode_type="text2video",
            shortcut_aspect="16:9", project_id="proj_sw", segment_id="segment_01",
            out_file=base_out, ledger_path=ledger_fp,
        )
        self.assertEqual(r_16_9["status"], "completed")
        self.assertEqual(Path(r_16_9["out_file"]), base_out)
        self.assertEqual(self.transport.count_exclusive(), 1)
        orig_16_9_bytes = b"ORIG_16_9_MARKER_" + (b"A" * 2048)
        base_out.write_bytes(orig_16_9_bytes)

        # Step 2: Switch to 9:16 -> new fingerprint, NOT masked, isolated out_file, preserves 16:9 clip! (2 bills)
        r_9_16 = self.client.generate_video(
            "switch scene", model="Wan 3.0 Prime", mode_type="text2video",
            shortcut_aspect="9:16", project_id="proj_sw", segment_id="segment_01",
            out_file=base_out, ledger_path=ledger_fp,
        )
        self.assertEqual(r_9_16["status"], "completed")
        self.assertNotEqual(r_9_16["request_fingerprint"], r_16_9["request_fingerprint"])
        self.assertNotEqual(Path(r_9_16["out_file"]), base_out)
        self.assertIn("9x16", Path(r_9_16["out_file"]).name)
        self.assertEqual(base_out.read_bytes(), orig_16_9_bytes)
        self.assertEqual(self.transport.count_exclusive(), 2)

        # Step 3: Switch back to 16:9 -> composite key hit -> skipped (0 new bills!)
        r_back = self.client.generate_video(
            "switch scene", model="Wan 3.0 Prime", mode_type="text2video",
            shortcut_aspect="16:9", project_id="proj_sw", segment_id="segment_01",
            out_file=base_out, ledger_path=ledger_fp,
        )
        self.assertEqual(r_back["status"], "skipped")
        self.assertEqual(Path(r_back["out_file"]), base_out)
        self.assertEqual(self.transport.count_exclusive(), 2)

        # Step 4: Legacy fingerprint-less ledger verification (--resume-legacy)
        leg_ledger = self.tmp / "legacy_ledger.jsonl"
        leg_file = self.tmp / "legacy_out" / "segment_01.mp4"
        leg_file.parent.mkdir(parents=True, exist_ok=True)
        leg_file.write_bytes(b"LEGACY_16_9_VIDEO_" + (b"Z" * 2048))
        # Legacy record stores model_key 'wanx3.0-prime' (testing model_key/display_name match P1-05) and NO fingerprint
        SubmissionLedger(leg_ledger).append({
            "segment_id": "segment_01",
            "exec_mode": "live",
            "status": "completed",
            "model": "wanx3.0-prime",
            "mode_type": "text2video",
            "project_id": "proj_old",
            "node_id": "vnode_old",
            "out_file": str(leg_file),
            "size_bytes": leg_file.stat().st_size,
        })

        # 4a. Without --resume-legacy -> NOT reused (runs live and isolates output path)
        bills_before = self.transport.count_exclusive()
        r_no_flag = self.client.generate_video(
            "legacy prompt", model="Wan 3.0 Prime", mode_type="text2video",
            shortcut_aspect="16:9", project_id="proj_leg", segment_id="segment_01",
            out_file=leg_file, ledger_path=leg_ledger, resume_legacy=False,
        )
        self.assertEqual(r_no_flag["status"], "completed")
        self.assertEqual(self.transport.count_exclusive(), bills_before + 1)
        self.assertNotEqual(Path(r_no_flag["out_file"]), leg_file)

        # 4b. With --resume-legacy, requesting 9:16 while actual dims are 1920x1080 -> REJECTED!
        leg_ledger2 = self.tmp / "legacy_ledger2.jsonl"
        SubmissionLedger(leg_ledger2).append({
            "segment_id": "segment_01",
            "exec_mode": "live",
            "status": "completed",
            "model": "wanx3.0-prime",
            "mode_type": "text2video",
            "out_file": str(leg_file),
            "size_bytes": leg_file.stat().st_size,
        })
        bills_b2 = self.transport.count_exclusive()
        r_leg_mismatch = self.client.generate_video(
            "legacy mismatch", model="Wan 3.0 Prime", mode_type="text2video",
            shortcut_aspect="9:16", project_id="proj_leg", segment_id="segment_01",
            out_file=leg_file, ledger_path=leg_ledger2, resume_legacy=True,
            video_dim_prober=lambda _p: (1920, 1080),
        )
        self.assertEqual(r_leg_mismatch["status"], "completed")
        self.assertEqual(self.transport.count_exclusive(), bills_b2 + 1)

        # 4c. With --resume-legacy, requesting 16:9 with 1920x1080 + matching model -> VERIFIED REUSE (0 bills!)
        bills_b3 = self.transport.count_exclusive()
        r_leg_ok = self.client.generate_video(
            "legacy ok reuse", model="Wan 3.0 Prime", mode_type="text2video",
            shortcut_aspect="16:9", project_id="proj_leg", segment_id="segment_01",
            out_file=leg_file, ledger_path=leg_ledger2, resume_legacy=True,
            video_dim_prober=lambda _p: (1920, 1080),
        )
        self.assertEqual(r_leg_ok["status"], "skipped")
        self.assertEqual(r_leg_ok["reason"], "legacy_verified_reuse")
        self.assertEqual(self.transport.count_exclusive(), bills_b3)

        # 4d. Unverifiable video dims (None, None) -> REJECTED!
        bills_b4 = self.transport.count_exclusive()
        r_leg_unver = self.client.generate_video(
            "legacy unverifiable", model="Wan 3.0 Prime", mode_type="text2video",
            shortcut_aspect="16:9", project_id="proj_leg", segment_id="segment_01",
            out_file=leg_file, ledger_path=leg_ledger2, resume_legacy=True,
            video_dim_prober=lambda _p: (None, None),
        )
        self.assertEqual(r_leg_unver["status"], "completed")
        self.assertEqual(self.transport.count_exclusive(), bills_b4 + 1)

    # ------------------------------------------------------------------
    # 7. P0-01: stage_only MUST NOT mask unresolved paid records
    # ------------------------------------------------------------------
    def test_07_p0_01_stage_only_never_masks_unresolved_paid_records(self) -> None:
        _, _, manifest = _create_v47_project(self.tmp / "p0_01_proj", project_aspect="16:9")
        ledger_fp = self.tmp / "p0_01_ledger.jsonl"
        out_mp4 = self.tmp / "p0_01_out" / "segment_01.mp4"

        # Step A: Live call times out during run_node AFTER reaching exclusive transport (1 paid attempt)
        self.transport.run_exception = CLICallError("gateway timeout after submit", code="CLI_TIMEOUT")
        with self.assertRaises(CLICallError):
            self.client.generate_episode_segment(
                None, "segment_01", delivery_manifest=manifest, model="Wan 3.0 Prime",
                project_name="P001Proj", out_file=out_mp4, stage_only=False, ledger_path=ledger_fp,
            )
        self.transport.run_exception = None
        paid_after_a = self.transport.count_exclusive()
        self.assertEqual(paid_after_a, 1)
        creates_after_a = self.transport.count_node_creates()
        last_a = SubmissionLedger(ledger_fp).read_all()[-1]
        self.assertEqual(last_a["status"], "submitted_unknown")
        pid_a, nid_a, fp_a = last_a["project_id"], last_a["node_id"], last_a["request_fingerprint"]

        # Step B1: Remote A is still in-flight -> stage_only(B) MUST reconcile & refuse to mask A!
        self.transport.remote_nodes[(pid_a, nid_a)] = {"nodeKey": nid_a, "status": "running", "data": {"status": "running"}}
        with self.assertRaises(LibTVError) as cm_stage_inf:
            self.client.generate_episode_segment(
                None, "segment_01", delivery_manifest=manifest, model="Wan 3.0 Prime",
                project_name="P001Proj", out_file=out_mp4, stage_only=True, ledger_path=ledger_fp,
            )
        self.assertEqual(cm_stage_inf.exception.code, "REMOTE_TASK_IN_FLIGHT")
        self.assertEqual(self.transport.count_node_creates(), creates_after_a)
        self.assertEqual(self.transport.count_exclusive(), paid_after_a)

        # Step B2: Even if a historic/polluted staged record is appended after submitted_unknown,
        # latest_by_composite() & live(A/B) MUST NOT let staged mask submitted_unknown!
        SubmissionLedger(ledger_fp).append({
            "segment_id": "segment_01",
            "request_fingerprint": fp_a,
            "effective_aspect": "16:9",
            "exec_mode": "stage_only",
            "status": "staged",
            "model": "Wan 3.0 Prime",
            "mode_type": "mixed2video",
            "project_id": pid_a,
            "node_id": "vnode_polluted_stage",
            "out_file": str(out_mp4),
            "size_bytes": 0,
        })
        self.assertEqual(
            SubmissionLedger(ledger_fp).latest_for_key("segment_01", fp_a)["status"],
            "submitted_unknown",
        )

        # Remote A finishes -> live(A/B) reconciles & downloads nid_a for 0 new paid calls!
        self.transport.remote_nodes[(pid_a, nid_a)] = {"nodeKey": nid_a, "status": "completed", "data": {"status": "completed"}}
        live_res = self.client.generate_episode_segment(
            None, "segment_01", delivery_manifest=manifest, model="Wan 3.0 Prime",
            project_name="P001Proj", out_file=out_mp4, stage_only=False, ledger_path=ledger_fp,
        )
        self.assertEqual(live_res["status"], "completed")
        self.assertEqual(live_res["node_id"], nid_a)
        self.assertEqual(self.transport.count_exclusive(), paid_after_a)
        self.assertTrue(out_mp4.is_file() and out_mp4.stat().st_size > 1024)

        # Step B3: End-to-end submitted_unknown(A) [remote already completed] -> stage_only(B) -> live(A/B) = 0 extra bills
        ledger_fp2 = self.tmp / "p0_01_ledger2.jsonl"
        out_mp4_2 = self.tmp / "p0_01_out2" / "segment_01.mp4"
        self.transport.run_exception = CLICallError("timeout2", code="CLI_TIMEOUT")
        with self.assertRaises(CLICallError):
            self.client.generate_episode_segment(
                None, "segment_01", delivery_manifest=manifest, model="Wan 3.0 Prime",
                project_name="P001Proj2", out_file=out_mp4_2, stage_only=False, ledger_path=ledger_fp2,
            )
        self.transport.run_exception = None
        paid_after_a2 = self.transport.count_exclusive()
        last_a2 = SubmissionLedger(ledger_fp2).read_all()[-1]
        self.transport.remote_nodes[(last_a2["project_id"], last_a2["node_id"])] = {
            "nodeKey": last_a2["node_id"], "status": "completed", "data": {"status": "completed"}
        }
        stage_b2 = self.client.generate_episode_segment(
            None, "segment_01", delivery_manifest=manifest, model="Wan 3.0 Prime",
            project_name="P001Proj2", out_file=out_mp4_2, stage_only=True, ledger_path=ledger_fp2,
        )
        self.assertEqual(stage_b2["status"], "completed")
        self.assertEqual(self.transport.count_exclusive(), paid_after_a2)
        live_ab2 = self.client.generate_episode_segment(
            None, "segment_01", delivery_manifest=manifest, model="Wan 3.0 Prime",
            project_name="P001Proj2", out_file=out_mp4_2, stage_only=False, ledger_path=ledger_fp2,
        )
        self.assertEqual(live_ab2["status"], "skipped")
        self.assertEqual(self.transport.count_exclusive(), paid_after_a2)

    # ------------------------------------------------------------------
    # 8. P0-02: Unified default WAL ledger & lock between CLI cmd_batch and MCP
    # ------------------------------------------------------------------
    def test_08_p0_02_cli_batch_and_mcp_share_default_ledger_and_lock(self) -> None:
        _, work_dir, manifest = _create_v47_project(self.tmp / "p0_02_proj", project_aspect="16:9")
        cli_parser = self.runner.build_parser()

        # Direction 1: CLI cmd_batch (omitting --ledger) -> MCP libtv_generate_episode_segment (omitting ledger_path)
        paid_0 = self.transport.count_exclusive()
        b_args = cli_parser.parse_args([
            "batch", "--delivery-manifest", str(manifest), "--segments", "segment_01",
            "--model", "Wan 3.0 Prime", "--mode", "mixed2video",
            "--project-id", "proj_shared_1", "--json",
        ])
        b_out, b_rc = self.runner.cmd_batch(self.client, b_args)
        self.assertEqual(b_rc, 0)
        self.assertEqual(self.transport.count_exclusive(), paid_0 + 1)
        expected_default_ledger = work_dir / ".libtv_submission_ledger.jsonl"
        self.assertEqual(Path(b_out["ledger"]), expected_default_ledger)
        self.assertTrue(expected_default_ledger.is_file())

        mcp_args = {
            "delivery_manifest": str(manifest),
            "segment_id": "segment_01",
            "model": "Wan 3.0 Prime",
            "mode": "mixed2video",
            "project_id": "proj_shared_1",
            "out_file": str(work_dir / "原始生成视频" / "segment_01.mp4"),
        }
        _validate_mcp_args_against_schema("libtv_generate_episode_segment", mcp_args)
        rpc_resp = mcp_server.handle_json_rpc(
            self.client,
            {"jsonrpc": "2.0", "id": 81, "method": "tools/call",
             "params": {"name": "libtv_generate_episode_segment", "arguments": mcp_args}},
        )
        assert rpc_resp is not None
        mcp_res = json.loads(rpc_resp["result"]["content"][0]["text"])
        self.assertEqual(mcp_res["status"], "skipped")
        self.assertEqual(Path(mcp_res["ledger_path"]), expected_default_ledger)
        self.assertEqual(self.transport.count_exclusive(), paid_0 + 1)

        # Direction 2: MCP first (omitting ledger_path) -> CLI cmd_batch second (omitting --ledger) = 0 duplicate bills
        _, work_dir2, manifest2 = _create_v47_project(self.tmp / "p0_02_proj_rev", project_aspect="9:16")
        paid_1 = self.transport.count_exclusive()
        mcp_args2 = {
            "delivery_manifest": str(manifest2),
            "segment_id": "segment_01",
            "model": "Wan 3.0 Prime",
            "mode": "mixed2video",
            "project_id": "proj_shared_2",
            "out_file": str(work_dir2 / "原始生成视频" / "segment_01.mp4"),
        }
        rpc_resp2 = mcp_server.handle_json_rpc(
            self.client,
            {"jsonrpc": "2.0", "id": 82, "method": "tools/call",
             "params": {"name": "libtv_generate_episode_segment", "arguments": mcp_args2}},
        )
        assert rpc_resp2 is not None
        mcp_res2 = json.loads(rpc_resp2["result"]["content"][0]["text"])
        self.assertEqual(mcp_res2["status"], "completed")
        self.assertEqual(self.transport.count_exclusive(), paid_1 + 1)

        b_args2 = cli_parser.parse_args([
            "batch", "--delivery-manifest", str(manifest2), "--segments", "segment_01",
            "--model", "Wan 3.0 Prime", "--mode", "mixed2video",
            "--project-id", "proj_shared_2", "--json",
        ])
        b_out2, b_rc2 = self.runner.cmd_batch(self.client, b_args2)
        self.assertEqual(b_rc2, 0)
        self.assertEqual(b_out2["skipped"], 1)
        self.assertEqual(self.transport.count_exclusive(), paid_1 + 1)

        # Legacy `.libtv_runner_ledger.jsonl` smooth backward-compatible migration & status command
        _, work_dir3, manifest3 = _create_v47_project(self.tmp / "p0_02_legacy_mig", project_aspect="16:9")
        dry_preview = self.client.generate_episode_segment(
            None, "segment_01", delivery_manifest=manifest3, model="Wan 3.0 Prime", dry_run=True
        )
        legacy_clip = work_dir3 / "原始生成视频" / "segment_01.mp4"
        legacy_clip.parent.mkdir(parents=True, exist_ok=True)
        legacy_clip.write_bytes(b"LEGACY_RUNNER_CLIP_" + (b"X" * 2048))
        legacy_runner_ledger = work_dir3 / ".libtv_runner_ledger.jsonl"
        SubmissionLedger(legacy_runner_ledger).append({
            "segment_id": "segment_01",
            "request_fingerprint": dry_preview["request_fingerprint"],
            "effective_aspect": "16:9",
            "exec_mode": "live",
            "status": "completed",
            "model": "Wan 3.0 Prime",
            "mode_type": "mixed2video",
            "project_id": "proj_old_runner",
            "node_id": "vnode_old_runner",
            "out_file": str(legacy_clip),
            "size_bytes": legacy_clip.stat().st_size,
        })
        paid_before_mig = self.transport.count_exclusive()
        mcp_mig = self.client.generate_episode_segment(
            None, "segment_01", delivery_manifest=manifest3, model="Wan 3.0 Prime",
            project_id="proj_old_runner", out_file=legacy_clip,
        )
        self.assertEqual(mcp_mig["status"], "skipped")
        self.assertEqual(self.transport.count_exclusive(), paid_before_mig)

        sta_args = cli_parser.parse_args(["status", "--episode-dir", str(work_dir2), "--json"])
        sta_out, sta_rc = self.runner.cmd_status(self.client, sta_args)
        self.assertEqual(sta_rc, 0)
        self.assertEqual(sta_out["completed"], 1)
        sta_leg_args = cli_parser.parse_args([
            "status", "--ledger", str(work_dir2 / ".libtv_runner_ledger.jsonl"), "--json"
        ])
        sta_leg_out, _ = self.runner.cmd_status(self.client, sta_leg_args)
        self.assertEqual(sta_leg_out["completed"], 1)

    # ------------------------------------------------------------------
    # 9. P1-06: Concurrent/interleaved heterogeneous aspect output isolation & atomic download
    # ------------------------------------------------------------------
    def test_09_p1_06_concurrent_heterogeneous_aspect_out_file_isolation_and_atomic_download(self) -> None:
        shared_dir = self.tmp / "p1_06_out"
        base_out = shared_dir / "segment_01.mp4"

        dl_entered = threading.Event()
        release_dl = threading.Event()

        class CoordinatedDownloadTransport(MockLibTVTransport):
            def run_raw(self, args: Sequence[str], **kwargs: Any) -> CLIResult:
                argv = [str(a) for a in args]
                if argv[:1] == ["download"]:
                    nid = argv[argv.index("-n") + 1]
                    out_dir = Path(argv[argv.index("-o") + 1])
                    out_dir.mkdir(parents=True, exist_ok=True)
                    if not dl_entered.is_set():
                        dl_entered.set()
                        release_dl.wait(timeout=5.0)
                    out_p = out_dir / f"{nid}.mp4"
                    payload = f"PAYLOAD_FOR_{nid}_".encode("utf-8") + (b"M" * 2048)
                    out_p.write_bytes(payload)
                    self._record("run_raw", argv, exclusive=False)
                    return CLIResult(argv=["libtv", *argv], returncode=0, stdout=str(out_p), stderr="", elapsed_sec=0.01)
                return super().run_raw(args, **kwargs)

        coord_transport = CoordinatedDownloadTransport(lock_path=self.tmp / "p1_06_run.lock")
        cli_16x9 = LibTVClient(
            transport=coord_transport,
            libtv_dir=self.libtv_dir,
            schema_cache_dir=self.cache_dir,
            offline_schema_dir=OFFLINE_SCHEMAS_DIR,
        )
        cli_9x16 = LibTVClient(
            transport=coord_transport,
            libtv_dir=self.libtv_dir,
            schema_cache_dir=self.cache_dir,
            offline_schema_dir=OFFLINE_SCHEMAS_DIR,
        )

        results: dict[str, dict[str, Any]] = {}
        errors: list[Exception] = []

        def _run_16_9() -> None:
            try:
                results["16:9"] = cli_16x9.generate_video(
                    "hetero aspect scene", model="Wan 3.0 Prime", mode_type="text2video",
                    shortcut_aspect="16:9", project_id="proj_iso", segment_id="segment_01",
                    out_file=base_out,
                )
            except Exception as exc:
                errors.append(exc)

        def _run_9_16() -> None:
            try:
                # Arrives while 16:9 has released submit_lock and is still mid-download (base_out not on disk yet!)
                dl_entered.wait(timeout=5.0)
                results["9:16"] = cli_9x16.generate_video(
                    "hetero aspect scene", model="Wan 3.0 Prime", mode_type="text2video",
                    shortcut_aspect="9:16", project_id="proj_iso", segment_id="segment_01",
                    out_file=base_out,
                )
            except Exception as exc:
                errors.append(exc)
            finally:
                release_dl.set()

        t1 = threading.Thread(target=_run_16_9)
        t2 = threading.Thread(target=_run_9_16)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(errors, [], f"Unexpected errors in concurrent heterogeneous run: {errors}")
        out_16_9 = Path(results["16:9"]["out_file"])
        out_9_16 = Path(results["9:16"]["out_file"])
        self.assertNotEqual(out_16_9, out_9_16)
        self.assertEqual(out_16_9, base_out)
        self.assertIn("9x16", out_9_16.name)
        self.assertTrue(out_16_9.is_file() and out_9_16.is_file())
        self.assertNotEqual(out_16_9.read_bytes(), out_9_16.read_bytes())
        # Zero leftover .part temporary files/dirs
        leftovers = [p.name for p in shared_dir.iterdir() if ".part." in p.name]
        self.assertEqual(leftovers, [])

        # Atomic download guard: small/corrupt download MUST NOT clobber existing target file
        original_good = b"INTACT_EXISTING_CLIP_" + (b"G" * 2048)
        base_out.write_bytes(original_good)
        self.transport.download_payload_bytes = b"tiny"
        with self.assertRaises(DownloadError) as cm_dl:
            self.client.download_node("proj_iso", "vnode_bad", base_out, min_bytes=1024)
        self.assertEqual(cm_dl.exception.code, "DOWNLOAD_FILE_TOO_SMALL")
        self.assertEqual(base_out.read_bytes(), original_good)
        self.assertEqual([p.name for p in shared_dir.iterdir() if ".part." in p.name], [])
        self.transport.download_payload_bytes = b"FAKE_MP4_HEADER_" + (b"0" * 2048)


if __name__ == "__main__":
    unittest.main(verbosity=2)
