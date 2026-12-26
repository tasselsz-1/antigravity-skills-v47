"""Offline integration tests for the multi-episode desk and board backend."""

from __future__ import annotations

import dataclasses
import http.client
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

HERE = Path(__file__).resolve().parent
TOOLS_DIR = HERE.parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from ext_collab.tests._episode_fixture import fixture

from ext_collab import agent_board, ext_desk, multi_episode
from ext_collab.agent_board import build_board_snapshot
from ext_collab.common import resolve_episode_paths
from ext_collab.ext_desk import Desk, DeskOptions, create_desk_server
from ext_collab.multi_episode import discover_episode_names, natural_episode_key


TOKEN = "offline_multi_episode_board_token_12345678"
EPISODES = ["第01集", "第02集", "第03集", "第10集"]


def _invoke_with_context(function, context):
    """Bind public constructors without depending on optional argument order.

    Required, unrecognized parameters deliberately fail rather than silently
    constructing a desk with the wrong project or episode.
    """
    signature = inspect.signature(function)
    positional = []
    keywords = {}
    for parameter in signature.parameters.values():
        if parameter.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        if parameter.name in context:
            value = context[parameter.name]
        elif parameter.default is not inspect.Parameter.empty:
            continue
        else:
            raise AssertionError(
                f"Missing test binding for {function.__qualname__}"
                f"{signature}: {parameter.name}"
            )
        if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
            positional.append(value)
        else:
            keywords[parameter.name] = value
    return function(*positional, **keywords)


def _values_for_key(value, key):
    """Find a field in nested JSON without assuming a presentation envelope."""
    if isinstance(value, dict):
        for name, child in value.items():
            if name == key:
                yield child
            yield from _values_for_key(child, key)
    elif isinstance(value, list):
        for child in value:
            yield from _values_for_key(child, key)


def _episode_rows(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("episodes"), list):
        return payload["episodes"]
    raise AssertionError(f"Expected an episodes array, got {payload!r}")


class GatedRunner:
    """A subprocess-compatible runner which never launches a real process."""

    def __init__(self):
        self.release = threading.Event()
        self.changed = threading.Condition()
        self.calls = []
        self.timeout_errors = []

    def __call__(self, *args, **kwargs):
        with self.changed:
            self.calls.append((args, kwargs))
            self.changed.notify_all()

        # A finite timeout also prevents a broken test from hanging discovery.
        if not self.release.wait(15):
            self.timeout_errors.append("Runner gate was not released")
            raise TimeoutError("Offline test runner gate was not released")

        command = args[0] if args else kwargs.get("args", [])
        empty = "" if kwargs.get("text") or kwargs.get("encoding") else b""
        return subprocess.CompletedProcess(command, 0, stdout=empty, stderr=empty)

    def wait_for_calls(self, count, timeout=5):
        with self.changed:
            return self.changed.wait_for(
                lambda: len(self.calls) >= count, timeout=timeout
            )


class MultiEpisodeBoardTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(self.temp) / "project"
        self.root.mkdir()
        self.state_dir = Path(self.temp) / "desk-state"
        self.state_dir.mkdir()
        self.token_file = self.state_dir / "desk_token.txt"
        self.token_file.write_text(TOKEN, encoding="utf-8")

        # Patch before constructing anything that might cache a state path.
        self.stack.enter_context(
            mock.patch.dict(
                os.environ,
                {"EXT_COLLAB_DESK_TOKEN_FILE": str(self.token_file)},
            )
        )

        fixture(self.root)
        originals = [
            path
            for path in self.root.rglob(EPISODES[0])
            if path.is_dir()
        ]
        self.assertTrue(originals, "fixture did not create an episode directory")

        # Clone every episode-scoped fixture directory, including analysis,
        # workspace, and any input directories required by the pipeline.
        for original in originals:
            for episode in EPISODES[1:]:
                destination = original.with_name(episode)
                if not destination.exists():
                    shutil.copytree(original, destination)

        # These deliberately contain no recognizable episode artifacts.
        for parent in {path.parent for path in originals}:
            for ignored in ("_hidden", ".dot", "unrelated-empty"):
                (parent / ignored).mkdir(exist_ok=True)

        self.runner = GatedRunner()
        self.paths = {
            episode: _invoke_with_context(
                resolve_episode_paths, self._context(episode)
            )
            for episode in EPISODES
        }

        context = self._context("第02集")
        context.update(
            paths=self.paths["第02集"],
            episode_paths=self.paths["第02集"],
            runner=self.runner,
        )
        self.options = _invoke_with_context(DeskOptions, context)
        context.update(options=self.options, opts=self.options)
        self.desk = _invoke_with_context(Desk, context)

        context.update(desk=self.desk, host="127.0.0.1", port=0, token=TOKEN)
        self.server = _invoke_with_context(create_desk_server, context)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            name="offline-multi-episode-desk",
            daemon=True,
        )
        self.thread.start()
        self.addCleanup(self._stop_server)

        status, _, payload = self.request(
            "POST", "/api/episodes/select", body={"episode": "第02集"}
        )
        self.assertIn(status, (200, 202), payload)
        self.assert_active("第02集")

    def _context(self, episode):
        return {
            "project": self.root,
            "project_root": self.root,
            "project_dir": self.root,
            "root": self.root,
            "episode": episode,
            "episode_name": episode,
            "episode_dir": episode,
            "token": TOKEN,
            "token_file": self.token_file,
            "state_dir": self.state_dir,
            "host": "127.0.0.1",
            "port": 0,
        }

    def _stop_server(self):
        # Release workers before shutting down HTTP or deleting their files.
        self.runner.release.set()
        try:
            self.server.shutdown()
        finally:
            self.server.server_close()
            self.thread.join(timeout=5)
        self.assertFalse(self.thread.is_alive(), "HTTP server did not stop")

        # Wait on any explicitly exposed desk workers as well.
        for attribute in ("thread", "_thread", "worker", "_worker"):
            worker = getattr(self.desk, attribute, None)
            if isinstance(worker, threading.Thread) and worker is not threading.current_thread():
                worker.join(timeout=5)

    def request(self, method, route, *, episode=None, body=None, token=TOKEN,
                query=None):
        parameters = dict(query or {})
        if episode is not None:
            parameters["episode"] = episode
        if parameters:
            route += ("&" if "?" in route else "?") + urlencode(parameters)

        headers = {}
        if token is not None:
            headers["X-Desk-Token"] = token
        encoded = None
        if body is not None:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        connection = http.client.HTTPConnection(
            "127.0.0.1", self.port, timeout=8
        )
        try:
            connection.request(method, route, body=encoded, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            response_headers = dict(response.getheaders())
            content_type = response.getheader("Content-Type", "")
            payload = (
                json.loads(raw.decode("utf-8"))
                if "json" in content_type and raw
                else raw
            )
            return response.status, response_headers, payload
        finally:
            connection.close()

    def get_json(self, route, *, episode=None):
        status, _, payload = self.request("GET", route, episode=episode)
        self.assertEqual(status, 200, payload)
        self.assertIsInstance(payload, (dict, list))
        return payload

    def assert_error(self, status, payload, expected_status, code):
        self.assertEqual(status, expected_status, payload)
        self.assertIsInstance(payload, dict)
        codes = list(_values_for_key(payload, "code"))
        # Some desk errors use {"error": "CODE", ...}.
        codes.extend(
            value for value in _values_for_key(payload, "error")
            if isinstance(value, str)
        )
        self.assertIn(code, codes, payload)

    def assert_active(self, episode):
        rows = _episode_rows(self.get_json("/api/episodes"))
        active = [row["name"] for row in rows if row.get("is_active")]
        self.assertEqual(active, [episode])

    def assert_selected_board(self, board, episode):
        rows = _episode_rows(board)
        current = [row["name"] for row in rows if row.get("is_current")]
        self.assertEqual(current, [episode])

    def assert_work_dir(self, payload, episode):
        values = list(_values_for_key(payload, "work_dir"))
        self.assertTrue(values, f"No work_dir in {payload!r}")
        expected = Path(self.paths[episode].work_dir).resolve()
        self.assertTrue(
            any(
                isinstance(value, str)
                and Path(value).resolve() == expected
                for value in values
            ),
            f"Expected work_dir {expected!s}; got {values!r}",
        )

    def assert_summary_schema(self, rows):
        self.assertEqual([row["name"] for row in rows], EPISODES)
        for row in rows:
            with self.subTest(episode=row["name"]):
                for key in (
                    "name", "status", "overall_pct",
                    "is_current", "is_active", "running",
                ):
                    self.assertIn(key, row)
                self.assertIsInstance(row["status"], str)
                self.assertIsInstance(row["overall_pct"], (int, float))
                self.assertNotIsInstance(row["overall_pct"], bool)
                self.assertGreaterEqual(row["overall_pct"], 0)
                self.assertLessEqual(row["overall_pct"], 100)
                for key in ("is_current", "is_active", "running"):
                    self.assertIsInstance(row[key], bool)

    def test_natural_sort_and_discovery(self):
        self.assertEqual(
            sorted(reversed(EPISODES), key=natural_episode_key), EPISODES
        )
        discovered = _invoke_with_context(
            discover_episode_names, self._context("第02集")
        )
        self.assertEqual(list(discovered), EPISODES)

    def test_get_api_episodes_and_board_snapshot(self):
        episodes = self.get_json("/api/episodes")
        board = self.get_json("/api/board")
        self.assert_summary_schema(_episode_rows(episodes))
        self.assert_summary_schema(_episode_rows(board))
        self.assert_selected_board(board, "第02集")
        self.assert_active("第02集")

    def test_query_param_episode_routing_without_mutating_active(self):
        board = self.get_json("/api/board", episode="第03集")
        self.assert_selected_board(board, "第03集")
        self.assert_work_dir(board, "第03集")
        self.assertTrue(
            list(_values_for_key(board, "pipeline")),
            f"Board omitted pipeline: {board!r}",
        )

        state = self.get_json("/api/state", episode="第03集")
        self.assert_work_dir(state, "第03集")
        self.assertTrue(
            list(_values_for_key(state, "pipeline")),
            f"State omitted pipeline: {state!r}",
        )

        p2 = self.get_json("/api/p2/state", episode="第03集")
        self.assert_work_dir(p2, "第03集")
        self.assert_active("第02集")
        self.assert_selected_board(self.get_json("/api/board"), "第02集")

    def test_post_episodes_select_switches_active_episode(self):
        status, _, payload = self.request(
            "POST", "/api/episodes/select", body={"episode": "第03集"}
        )
        self.assertEqual(status, 200, payload)
        self.assert_active("第03集")
        self.assert_selected_board(self.get_json("/api/board"), "第03集")

        persisted = self.state_dir / "last_episode_dir.txt"
        self.assertTrue(persisted.is_file(), persisted)
        self.assertEqual(
            Path(persisted.read_text(encoding="utf-8").strip()).name, "第03集"
        )

    def test_invalid_and_traversal_episode_rejected(self):
        for route in ("/api/board", "/api/state", "/api/p2/state"):
            for episode, expected_status, code in (
                ("../第01集", 400, "INVALID_EPISODE"),
                ("a/b", 400, "INVALID_EPISODE"),
                ("第99集", 404, "EPISODE_NOT_FOUND"),
            ):
                with self.subTest(route=route, episode=episode):
                    status, _, payload = self.request(
                        "GET", route, episode=episode
                    )
                    self.assert_error(status, payload, expected_status, code)
        self.assert_active("第02集")

    def test_concurrent_independent_advance_two_episodes(self):
        for ep in ("第02集", "第03集"):
            status, _, payload = self.request(
                "POST", "/api/advance", episode=ep, body={}
            )
            self.assert_error(status, payload, 410, "LEGACY_ARCHIVED")
        rows = {
            row["name"]: row
            for row in _episode_rows(self.get_json("/api/episodes"))
        }
        self.assertFalse(rows["第02集"]["running"])
        self.assertFalse(rows["第03集"]["running"])
        self.assert_active("第02集")

    def test_asset_path_isolation_per_episode(self):
        image = Path(self.paths["第02集"].work_dir) / "_ext_handoff" / "sample.png"
        image.parent.mkdir(parents=True, exist_ok=True)
        # A complete one-pixel PNG, not merely a file with a PNG extension.
        import base64

        contents = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0l"
            "EQVR42mP8/x8AAwMCAO+aL1sAAAAASUVORK5CYII="
        )
        image.write_bytes(contents)

        status, headers, payload = self.request(
            "GET", "/api/asset", episode="第02集",
            query={"path": str(image.resolve())},
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload, contents)
        self.assertIn("image/png", headers.get("Content-Type", ""))

        status, _, payload = self.request(
            "GET", "/api/asset", episode="第03集",
            query={"path": str(image.resolve())},
        )
        self.assert_error(status, payload, 403, "PATH_FORBIDDEN")

    def test_post_advance_body_episode_strips_key(self):
        status, _, payload = self.request(
            "POST", "/api/advance", body={"episode": "第03集"}
        )
        # Episode key must be stripped before DeskOptions validation (not INVALID_OPTIONS),
        # then fail closed on archived Gen-2 P1 autopilot.
        self.assert_error(status, payload, 410, "LEGACY_ARCHIVED")
        self.assert_active("第02集")

    def test_external_lock_reflected_in_episode_summary(self):
        def locked_result(original):
            flags = {
                "locked": True,
                "is_locked": True,
                "exists": True,
                "active": True,
                "alive": True,
                "pid_alive": True,
                "running": True,
                "external_locked": True,
                "external": True,
                "busy": True,
                "pid": os.getpid(),
                "status": "running",
            }
            if isinstance(original, bool):
                return True
            if dataclasses.is_dataclass(original):
                names = {field.name for field in dataclasses.fields(original)}
                return dataclasses.replace(
                    original, **{k: v for k, v in flags.items() if k in names}
                )
            if isinstance(original, dict):
                return {**original, **flags}
            if original is None:
                return flags
            raise AssertionError(
                f"Unsupported inspect_episode_lock result: {original!r}"
            )

        def wrapper(original):
            def inspect_lock(*args, **kwargs):
                result = original(*args, **kwargs)
                target = repr((args, kwargs))
                if "第03集" in target:
                    return locked_result(result)
                return result
            return inspect_lock

        with ExitStack() as patches:
            patched = 0
            for module in (multi_episode, agent_board, ext_desk):
                original = getattr(module, "inspect_episode_lock", None)
                if callable(original):
                    patches.enter_context(
                        mock.patch.object(
                            module, "inspect_episode_lock",
                            side_effect=wrapper(original),
                        )
                    )
                    patched += 1
            self.assertGreater(patched, 0, "No inspect_episode_lock seam found")

            rows = {
                row["name"]: row
                for row in _episode_rows(self.get_json("/api/episodes"))
            }
            self.assertEqual(rows["第03集"]["status"], "running")
            self.assertIs(rows["第03集"]["external_locked"], True)
            self.assertIs(rows["第03集"]["running"], True)
            self.assertFalse(rows["第02集"]["running"])

    def test_standalone_build_board_snapshot_backward_compat(self):
        # This call must not depend on a request handler or query context.
        board = build_board_snapshot(self.desk)
        self.assertIsInstance(board, dict)
        self.assert_summary_schema(_episode_rows(board))
        self.assert_selected_board(board, "第02集")
        json.dumps(board, ensure_ascii=False)

    def test_invalid_selection_does_not_change_active_or_persisted_episode(self):
        persisted = self.state_dir / "last_episode_dir.txt"
        before = persisted.read_bytes() if persisted.exists() else None
        for episode, status_code, code in (
            ("../第01集", 400, "INVALID_EPISODE"),
            ("第99集", 404, "EPISODE_NOT_FOUND"),
        ):
            with self.subTest(episode=episode):
                status, _, payload = self.request(
                    "POST", "/api/episodes/select", body={"episode": episode}
                )
                self.assert_error(status, payload, status_code, code)
                self.assert_active("第02集")
                after = persisted.read_bytes() if persisted.exists() else None
                self.assertEqual(after, before)

    def test_unauthenticated_selection_cannot_change_active_episode(self):
        status, _, payload = self.request(
            "POST", "/api/episodes/select",
            body={"episode": "第03集"}, token=None,
        )
        self.assertIn(status, (401, 403), payload)
        self.assert_active("第02集")


if __name__ == "__main__":
    unittest.main()
