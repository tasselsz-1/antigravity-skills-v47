"""Durable, episode-scoped intake, compliant single-flight Flow dispatch, four-candidate QC and asset handoff."""
from __future__ import annotations

import copy
import errno
import hashlib
import inspect
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

from .common import read_json, sha256_file, utc_now_iso, write_json_atomic
from .historical_profiles import infer_aspect_for_profile
from .p2_desk import BATCH_OPS, FLOW_RUNNER, sanitize_text
from .p2_pack import find_flow_job_entry, load_batch_jobs

_OBSERVE_ONLY = object()
STOP_CODES = {43, 44, 45, 47, 48, 403, 429}
CONSERVATIVE_V21_FLAGS = (
    "--max-recaptcha-10m", "6",
    "--max-per-hour", "15",
    "--s2s-gap-sec", "85.0",
    "--finish-floor-sec", "22.0",
    "--i2i-extra-gap-min", "20.0",
    "--i2i-extra-gap-max", "35.0",
)


class FlowObservationError(RuntimeError):
    """A local runner receipt requiring isolation or human reconciliation."""

    def __init__(self, reason, *, code=None, profile=None):
        super().__init__(reason)
        self.code = code
        self.profile = profile


def _flow_failure_log_code(entry, state_file, job_id):
    """Match the final state to its own classified event, never to an older attempt."""
    reason = entry.get("error")
    stamp = entry.get("updated_at")
    if not isinstance(reason, str) or not reason or not isinstance(stamp, str) or not stamp:
        return None
    log_path = _safe(state_file.parent, "flow_image_log.jsonl", state_file.parent)
    if not log_path.is_file():
        return None
    categories = {"WAF_403": 43, "AUTH_LOCK": 43, "RECONCILE": 44, "CREDIT_GUARD_ABORT": 45,
                  "MODEL_QUOTA_EXCEEDED": 46, "CONTENT_POLICY": 47, "HARD_BLOCK": 48, "RATE_LIMIT": 429}
    matched = None
    with log_path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if (isinstance(event, dict) and event.get("job_id") == job_id
                    and event.get("reason") == reason and event.get("exit_code") == entry.get("gflow_exit")
                    and isinstance(event.get("ts"), str) and event["ts"] >= stamp):
                matched = categories.get(event.get("event"))
    return matched


def _flow_exit_code(entry, state_file, job_id):
    status = entry.get("status")
    if str(entry.get("http_status")) in {"403", "429"}:
        return int(entry["http_status"])
    for field in ("exit_code", "last_exit_code", "error_code"):
        value = str(entry.get(field, "")).strip()
        if value.isdecimal():
            return int(value)
    if status in {"FAILED", "IN_FLIGHT_UNCERTAIN"}:
        classified = _flow_failure_log_code(entry, state_file, job_id)
        if classified is not None:
            return classified
    # A running request is also marked IN_FLIGHT_UNCERTAIN until its final receipt.
    if status == "IN_FLIGHT_UNCERTAIN" and entry.get("error") and entry.get("gflow_exit") is not None:
        return 44
    terminal_status = {"SAME_IMAGE_SUSPECT": 49, "CONTENT_POLICY": 47, "WAF_403": 403,
                       "QUOTA_DEFERRED": 46}
    if status in terminal_status:
        return terminal_status[status]
    return None


def _flow_owner(item, doc, entry, *, hard_stop):
    observed = entry.get("profile") or doc.get("flow_profile") or doc.get("profile")
    project = entry.get("project_id") or doc.get("flow_project_id")
    expected_profile, expected_project = item.get("flow_profile"), item.get("flow_project_id")
    if ((expected_profile and observed != expected_profile)
            or (expected_project and project != expected_project and (project or not hard_stop))):
        raise FlowObservationError("Flow 回执缺少计划归属或与已绑定账号、项目不一致")
    if observed and (not isinstance(observed, str) or
                     any(doc.get(key) not in (None, "", observed) for key in ("profile", "flow_profile"))):
        raise FlowObservationError("Flow 回执的账号字段不一致")
    return observed, project


class MediaStagePlugin(Protocol):
    modality: str

    def preflight(self, unit_id: str, **kwargs) -> dict: ...


class MediaAutopilotBase(ABC):
    @abstractmethod
    def state(self) -> dict: ...

    @abstractmethod
    def ingest(self, **kwargs) -> dict: ...


class P4VideoAutopilotStub:
    modality = "video"

    def __init__(self, paths, *, daemon_manager=None):
        self.paths = paths
        self.daemon_manager = daemon_manager

    def preflight(self, unit_id, *, profile=None, project_id=None):
        from .p2_asset_ledger import sync_episode_ledger

        row = sync_episode_ledger(self.paths, write=False)["units"].get(unit_id, {})
        reasons = []
        if not row.get("p4_zero_upload_eligible"):
            reasons.append(row.get("p4_gate_reason") or "缺少可复用的台账记录")
        if profile and profile != row.get("flow_profile"):
            reasons.append("定稿账号不一致")
        if project_id and project_id != row.get("flow_project_id"):
            reasons.append("定稿项目不一致")
        wait = None
        if row.get("flow_profile"):
            from .p2_flow_daemon_mgr import FlowDaemonManager

            manager = self.daemon_manager or FlowDaemonManager()
            status = manager.preflight(row["flow_profile"], modality="video")
            wait = status.get("next_ready_sec")
            if not status.get("ready"):
                reasons.append(
                    "submission_paused" if status.get("submission_paused")
                    else ("cooldown" if wait else status["status"])
                )
        return {"unit_id": unit_id, "eligible": not reasons, "reasons": reasons,
                "next_ready_sec": wait, "implemented": False}


def _new_state():
    return {"version": 1, "paused": False, "units": {}, "batches": {},
            "accounts": {}, "config": {"qc_backend": "codex_sol",
            "qc_concurrency": 4, "qc_model": None,
            "qc_reasoning_effort": "high", "pace": "conservative_v21",
            "watch_inbox": False, "auto_generate": False}}


@contextmanager
def _file_lock(path, *, wait_for_writer=False):
    """Serialize desk and CLI writers, including clients in other processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            if stream.seek(0, 2) == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            deadline = time.monotonic() + (480 if wait_for_writer else 0)
            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EDEADLK) or time.monotonic() >= deadline:
                        raise
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


@contextmanager
def _selection_lock(state_path):
    # Share the runner's exclusive-create protocol. Only a local QC receipt waits
    # for an active writer. A stale or unreadable lock is left for reconciliation.
    lock = state_path.with_suffix(".lock")
    deadline = time.monotonic() + 480
    while True:
        try:
            handle = lock.open("x", encoding="utf8")
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise RuntimeError("Flow 状态写锁仍占用，请核对回执")
            time.sleep(0.1)
    try:
        with handle:
            json.dump({"pid": os.getpid(), "ts": time.time()}, handle)
        yield
    finally:
        lock.unlink()


def _pause_receipt(path, key, entry):
    return hashlib.sha256(json.dumps([str(path), key, entry], sort_keys=True).encode()).hexdigest()


def _safe(base, raw, root):
    path = (base / raw).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("路径超出工程范围")
    return path


def _owner_alive(pid):
    if type(pid) is not int or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes
        from ctypes.wintypes import DWORD, HANDLE

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = HANDLE
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            code = DWORD()
            return bool(kernel.GetExitCodeProcess(HANDLE(handle), ctypes.byref(code)) and code.value == 259)
        finally:
            kernel.CloseHandle(HANDLE(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _redact(value):
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, list):
        return [_redact(x) for x in value]
    if isinstance(value, dict):
        return {key: _redact(item) for key, item in value.items()}
    return value


class P2Autopilot(MediaAutopilotBase):
    modality = "image"

    def __init__(self, paths, *, asset_url=None, qc_adapter=None, notifier=None,
                 batch_runner=None, interval_sec=5, account_reader=None, daemon_manager=None,
                 flow_executor=None):
        from .p2_notifier import P2Notifier

        from .p2_flow_daemon_mgr import FlowDaemonManager, read_account_states

        self.daemon_manager = daemon_manager or FlowDaemonManager()
        self.account_reader = account_reader or read_account_states
        self.cached_accounts = {}
        self.accounts_expires = 0.0
        self.paths = paths
        self.state_path = paths.handoff_dir / "p2_autopilot_state.json"
        self.review_path = paths.handoff_dir / "human_review_queue.json"
        self.lock_path = paths.handoff_dir / ".p2_autopilot.lock"
        self.lock = threading.RLock()
        self.asset_url = asset_url or (lambda _: None)
        self.notifier = notifier or P2Notifier(paths)
        self.qc_adapter = qc_adapter
        self.batch_runner = batch_runner or self._batch_run
        self.flow_executor = flow_executor or self._default_flow_executor
        self.interval_sec = interval_sec
        self.thread = None
        self.pool = None
        self.gen_pool = None
        self.observations_pool = None
        self.futures = set()
        self.gen_futures = set()
        self.gen_profiles = set()
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.inbox = None
        self.plugins = {"image": self, "video": P4VideoAutopilotStub(paths, daemon_manager=self.daemon_manager)}

    def register_plugin(self, plugin: MediaStagePlugin):
        if plugin.modality in self.plugins:
            raise ValueError("该媒体类型已注册")
        self.plugins[plugin.modality] = plugin

    def preflight(self, unit_id):
        row = self._read()["units"].get(unit_id)
        return {"ready": bool(row and row["status"] == "WAITING_CANDIDATES")}

    def _read(self):
        with self.lock:
            return read_json(self.state_path, _new_state())

    @contextmanager
    def _edit(self):
        with self.lock, _file_lock(self.lock_path):
            data = self._read()
            old_plan_count = len(data.get("intake_plans", []))
            yield data
            write_json_atomic(self.state_path, data)
            history = data.get("intake_plans", [])
            plan_path = self.paths.handoff_dir / "autopilot_plan.json"
            if history and (len(history) != old_plan_count or not plan_path.is_file()):
                write_json_atomic(plan_path, {"intakes": history,
                    "projects": [project for intake in history for project in intake["projects"]],
                    "submission_paused": data["submission_paused"]})
            write_json_atomic(self.review_path, {
                "items": self._reviews(data), "updated_at": utc_now_iso()})

    @staticmethod
    def _reviews(data):
        return [dict(item["review"], unit_id=uid, ref_paths=item["refs"],
                     candidate_paths=item["candidate_paths"],
                     compare_sheet=item.get("compare_sheet"))
                for uid, item in data["units"].items()
                if item["status"] == "NEEDS_USER_REVIEW"]

    def _url(self, value):
        return self.asset_url(Path(value)) if value else None

    def _account_slot(self, profile):
        # Shared by independent desk processes and episodes using the same Flow installation.
        home = os.environ.get("GFLOW_CLI_HOME")
        if not home:
            home = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_DATA_HOME")
                        or Path.home() / ".local" / "share") / "ffroliva" / "gflow-cli"
        key = hashlib.sha256(profile.casefold().encode()).hexdigest()
        return Path(home) / "p2_dispatch" / (key + ".json")

    def _set_slot(self, profile, uid, status, *, code=None, claim=None):
        path = self._account_slot(profile)
        with _file_lock(path.with_suffix(".lock")):
            old = read_json(path, {})
            source = str(self.state_path.resolve())
            owned = old.get("source") == source and old.get("unit_id") == uid
            if status == "generate" and old:
                if old.get("status") == "generate" and not _owner_alive(old.get("owner_pid")):
                    raise RuntimeError("发现已中断的 Flow 账号占用记录，请人工对账")
                return False
            if status == "pause" and old.get("status") in {"pause", "stop"} and not owned:
                return False
            if status == "release":
                if owned and old.get("status") == "generate" and old.get("claim") == claim:
                    path.unlink()
            elif status == "resume":
                if old and (not owned or old.get("status") != "pause"):
                    raise ValueError("请在暂停派单的原集核对账号状态")
                path.unlink(missing_ok=True)
            elif status == "stop" or (status == "pause" and old.get("status") != "stop") or status == "generate":
                write_json_atomic(path, {"status": status, "source": source, "unit_id": uid,
                                         "owner_pid": os.getpid(), "exit_code": code, "claim": claim})
            return True

    def _accounts(self, data):
        with self.lock:
            if time.monotonic() >= self.accounts_expires:
                self.cached_accounts = self.account_reader()
                self.accounts_expires = time.monotonic() + 15
            states = copy.deepcopy(self.cached_accounts)
        for profile, cfg in data["accounts"].items():
            row = states.setdefault(profile, {"status": "disabled"})
            row["enabled"] = bool(cfg.get("enabled", True)) and row.get("enabled", True)
            shared = read_json(self._account_slot(profile), {})
            if shared.get("source") != str(self.state_path.resolve()) and shared.get("status") in {"pause", "stop"}:
                shared_status = shared["status"]
                row["foreign_pause"] = True
                if shared_status == "stop":
                    row.update(status="breaker_open", breaker_open=True, local_stop=shared)
                else:
                    row.update(status="cooldown", local_pause=shared)
            elif cfg.get("local_stop"):
                row.update(status="breaker_open", breaker_open=True, breaker_requires_manual_reset=True,
                           local_stop=copy.deepcopy(cfg["local_stop"]))
            elif cfg.get("local_pause"):
                row["local_pause"] = copy.deepcopy(cfg["local_pause"])
                if row.get("status") == "healthy":
                    row["status"] = "cooldown"
            elif not row["enabled"]:
                row["status"] = "disabled"
        return states

    def state(self):
        data = self._read()
        reviews = self._reviews(data)
        for item in reviews:
            item["ref_urls"] = [self._url(p) for p in item["ref_paths"]]
            item["candidate_urls"] = [self._url(p) for p in item["candidate_paths"]]
            item["compare_sheet_url"] = self._url(item.get("compare_sheet"))
        for batch in data["batches"].values():
            batch["contact_url"] = self._url(batch.get("contact_path"))
        return {**data, "units": list(data["units"].values()),
                "flow_accounts": self._accounts(data), "human_review_queue": reviews,
                "plugins": list(self.plugins)}

    def ledger_state(self):
        return read_json(self.paths.work_dir / "p2_p4_asset_ledger.json", {"units": {}})

    def ledger_sync(self):
        from .p2_asset_ledger import sync_episode_ledger

        return sync_episode_ledger(self.paths)

    def ingest(self, **kwargs):
        from .p2_pack_ingest import inspect_and_ingest_package

        auto_generate = kwargs.pop("auto_generate", None)
        if auto_generate is not None and type(auto_generate) is not bool:
            raise ValueError("auto_generate 须为布尔值")
        result = inspect_and_ingest_package(self.paths, **kwargs)
        if not result["ok"]:
            return result
        from .p2_autopilot_planner import build_autopilot_plan, load_existing_projects

        public_result = {key: result[key] for key in ("ok", "package_type", "missing", "errors",
                                                       "skipped") if key in result}
        added = []
        missing_sources = []
        with self._edit() as data:
            if auto_generate is not None:
                data["config"]["auto_generate"] = auto_generate
            fresh = []
            for row in result["units"]:
                uid = row["unit_id"]
                previous = data["units"].get(uid)
                if previous is None:
                    fresh.append(row)
                elif row["batch_dir"] != previous["batch_dir"]:
                    raise ValueError(f"重复单元跨批次 {uid}")
                elif previous["status"] == "WAITING_REFERENCE" and row.get("source_ref"):
                    previous.update(status="WAITING_CANDIDATES", source_ref=row["source_ref"], refs=row["refs"])
                    previous.pop("error", None)
            if not fresh:
                self.wake.set()
                return {**public_result, "queued": [], "queued_count": 0}
            fresh_ids = {row["unit_id"] for row in fresh}
            explicit = result.get("account_assignments")
            if explicit is not None:
                explicit = {profile: [{**part, "units": [u for u in part["units"] if u in fresh_ids]}
                            for part in parts if fresh_ids.intersection(part["units"])]
                            for profile, parts in explicit.items()}
                explicit = {profile: parts for profile, parts in explicit.items() if parts}
            history = data.setdefault("intake_plans", [])
            existing = load_existing_projects(self.paths)
            known_ids = {(r["profile"], r["project_id"]) for r in existing}
            for intake in history:
                for project in intake["projects"]:
                    if (project["profile"], project["project_id"]) not in known_ids:
                        continue
                    pending = [uid for uid in project["units"]
                               if data["units"][uid]["status"] not in {"SAVED", "FINALIZED"}]
                    if pending:
                        existing.append({**project, "units": pending,
                                         "project_tiles_snapshot": project["peak_tiles"]})
            plan = build_autopilot_plan(fresh, account_states=self._accounts(data),
                                        existing_states=existing, account_assignments=explicit)
            plan["admitted_at"] = utc_now_iso()
            history.append(plan)
            owners = {}
            for profile, parts in plan["account_assignments"].items():
                for slice_idx, part in enumerate(parts):
                    for uid in part["units"]:
                        owners[uid] = (profile, part, slice_idx)
            data["submission_paused"] = plan["submission_paused"]
            for row in fresh:
                uid = row["unit_id"]
                item = {k: row[k] for k in ("unit_id", "batch_id", "batch_dir", "jobs_file",
                        "wave", "prompt_path", "refs", "visible_characters", "source_ref", "output_dir",
                        "aspect_ratio", "remake_profile", "depends_on", "parent_shot_id",
                        "chain_from_prev", "reuse_prev_end", "reuse_source_unit_id", "reuse_source_path",
                        "camera_anchor_unit_id", "camera_anchor_path", "target_path", "frame_type", "segment")
                        if k in row}
                item.update(status="WAITING_CANDIDATES" if row.get("source_ref") else "WAITING_REFERENCE",
                            remedy_count=0, intake_plan=len(history),
                            exact_person_count=row.get("exact_person_count",
                                                row.get("exact_people_count", row.get("people_count"))))
                if item["status"] == "WAITING_REFERENCE":
                    item["error"] = "未声明原片净参考，请补齐 source_frame 后重新接入"
                    missing_sources.append(uid)
                if uid in owners:
                    profile, part, slice_idx = owners[uid]
                    data["accounts"].setdefault(profile, {"enabled": True})
                    item.update(flow_profile=profile, flow_project_id=part.get("project_id"),
                                flow_work_dir=part.get("work_dir"), flow_slice_index=slice_idx)
                data["units"][uid] = item
                data["batches"].setdefault(item["batch_id"], {"status": "OPEN"})
                added.append(uid)
            bound = {}
            for unit in data["units"].values():
                if unit.get("flow_work_dir"):
                    work = _safe(self.paths.batches_dir, unit["flow_work_dir"], self.paths.batches_dir)
                    profile = unit.get("flow_profile")
                    if bound.setdefault(work, profile) != profile:
                        raise ValueError("同一 Flow 工作目录不能跨账号共用")
        self.wake.set()
        if missing_sources:
            self.notifier.notify("missing_reference", "请补齐原片净参考 " + "、".join(missing_sources))
        return {**public_result, "queued": added, "queued_count": len(added),
                "waiting_reference": missing_sources}

    def _recover(self):
        state = self._read()
        stages = {"GENERATING", "QC_RUNNING", "SAVING", "BUILDING_REVIEW", "BUILDING_CONTACT", "FINALIZING"}
        if not any(row["status"] in stages for group in ("units", "batches")
                   for row in state[group].values()):
            return
        interrupted = []
        pause_queue = False
        with self._edit() as data:
            for group in ("units", "batches"):
                for key, record in data[group].items():
                    if record["status"] not in stages or _owner_alive(record.get("owner_pid")):
                        continue
                    old = record["status"]
                    if old == "GENERATING" and record.get("flow_profile"):
                        profile = record["flow_profile"]
                        self._set_slot(profile, key, "stop", code=44)
                        data["accounts"].setdefault(profile, {})["local_stop"] = {
                            "unit_id": key, "exit_code": 44, "observed_at": utc_now_iso(),
                            "daemon_stop": "UNCONFIRMED"}
                    else:
                        pause_queue = True
                    record.update(status="STOPPED", interrupted_stage=old,
                                  error="上次作业中断，请核对结果与门禁回执后人工处理")
                    interrupted.append(f"{key} ({old})")
            if pause_queue:
                data.update(paused=True, error="上次作业中断，待人工对账")
        if interrupted:
            self.notifier.notify("error", "待人工对账 " + "、".join(interrupted))

    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return
            self._recover()
            self.stop.clear()
            self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="P2-QC")
            self.gen_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="P2-FlowGen")
            self.observations_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="P2-stop")
            self.thread = threading.Thread(target=self._loop, name="P2-watch", daemon=True)
            self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread:
            self.thread.join()
        if self.inbox:
            self.inbox.stop()
            self.inbox = None
        if self.gen_pool:
            self.gen_pool.shutdown(wait=True)
            self.gen_pool = None
        if self.pool:
            self.pool.shutdown(wait=True)
            self.pool = None
        if self.observations_pool:
            self.observations_pool.shutdown(wait=True)
            self.observations_pool = None
        stop_all = getattr(self.daemon_manager, "stop_all", None)
        if callable(stop_all):
            try:
                outcomes = stop_all()
                for outcome in outcomes if isinstance(outcomes, list) else []:
                    if not outcome.get("stopped"):
                        self.notifier.notify("error", f"托管会话关停未确认 {outcome.get('profile')}")
            except (OSError, RuntimeError) as exc:
                self.notifier.notify("error", sanitize_text(str(exc)))

    def _loop(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                self.tick()
            except Exception as exc:
                self._halt(None, exc)
            self.wake.wait(self.interval_sec)

    def _halt(self, uid, exc):
        reason = sanitize_text(str(exc))[:800]
        with self._edit() as data:
            data.update(paused=True, error=reason)
            if uid:
                data["units"][uid].update(status="STOPPED", error=reason)
        self.notifier.notify("error", reason, unit_id=uid or "")

    def _stop_observation(self, uid, error, *, expected_status="WAITING_CANDIDATES"):
        profile, code = error.profile, error.code
        if code in STOP_CODES and not profile:
            self._halt(uid, error)
            return
        reason = sanitize_text(str(error))
        with self._edit() as data:
            row = data["units"][uid]
            account_stop = bool(profile and code in STOP_CODES and row.get("flow_profile") == profile)
            if row["status"] != expected_status:
                return
            row.pop("owner_pid", None)
            row.update(status="STOPPED", error=reason, observed_exit_code=code)
            if account_stop:
                account = data["accounts"].setdefault(profile, {})
                if account.get("local_stop"):
                    return
                if data["config"].get("auto_generate") or expected_status == "GENERATING":
                    self._set_slot(profile, uid, "stop", code=code)
                account["local_stop"] = {"unit_id": uid, "exit_code": code,
                                         "observed_at": utc_now_iso(), "daemon_stop": "PENDING"}
                for other in data["units"].values():
                    if (other.get("flow_profile") == profile
                            and other["status"] in {"WAITING_CANDIDATES", "WAITING_REFERENCE"}):
                        other.update(status="STOPPED", error=reason, observed_exit_code=code)
        profile = profile if account_stop else None
        if self.observations_pool is None:
            self._finish_observation(uid, profile, code, reason)
        else:
            future = self.observations_pool.submit(self._finish_observation, uid, profile, code, reason)
            future.add_done_callback(self._done)

    def _finish_observation(self, uid, profile, code, reason):
        # The persistent stop claim precedes any access to a registered daemon.
        if profile:
            try:
                result = (self.daemon_manager.stop_daemon(profile, force=True)
                          if profile in self.account_reader() else {"status": "UNCONFIRMED"})
                outcome = result["status"]
                detail = result.get("reason") or result.get("exit_code")
            except Exception as exc:
                outcome, detail = "STOP_FAILED", str(exc)
            with self._edit() as data:
                record = data["accounts"][profile]["local_stop"]
                record["daemon_stop"] = outcome
                if detail is not None:
                    record["daemon_stop_detail"] = sanitize_text(detail)[:300]
        try:
            if profile:
                self.notifier.notify("breaker", f"账号 {profile} 已隔离。{reason}。会话停止结果 {outcome}",
                                     unit_id=uid, dedup_key=f"flow-stop:{profile}:{uid}:{code}")
            else:
                self.notifier.notify("error", reason, unit_id=uid)
        except Exception as exc:
            with self._edit() as data:
                data["units"][uid]["alert_error"] = sanitize_text(str(exc))[:300]

    def _dispatch_allowed(self, profile, unit_id):
        data = self._read()
        row = data["units"][unit_id]
        account = data["accounts"].get(profile, {})
        slot = read_json(self._account_slot(profile), {})
        return (not self.stop.is_set() and not data["paused"] and data["config"].get("auto_generate")
                and account.get("enabled", True) and not account.get("local_stop") and not account.get("local_pause")
                and row["status"] == "GENERATING" and row.get("flow_profile") == profile
                and slot.get("status") == "generate" and slot.get("unit_id") == unit_id
                and slot.get("source") == str(self.state_path.resolve()) and slot.get("claim") == row.get("flow_claim"))

    def _default_flow_executor(self, plan_cmd, run_cmd, *, profile, unit_id, work_dir):
        path = work_dir / "flow_image_plan.json"
        prior = read_json(path)
        manifest = plan_cmd[plan_cmd.index("--jobs-file") + 1]
        owned = (isinstance(prior, dict) and len(prior.get("jobs", [])) == 1
                 and prior["jobs"][0].get("meta", {}).get("jobs_file") == manifest)
        # Preserve a hand-authored or batch-wide plan. Validate our selected job
        # offline, then reuse the existing plan only if run would submit the same job.
        with tempfile.TemporaryDirectory(dir=work_dir) as staging:
            command = list(plan_cmd)
            if prior is not None and not owned:
                command[command.index("--work-dir") + 1] = staging
            plan_proc = subprocess.run(command, capture_output=True, text=True,
                                       encoding="utf8", errors="replace", check=False)
            if prior is not None and not owned and plan_proc.returncode == 0:
                proposed = read_json(Path(staging) / path.name)
                old_jobs = [j for j in prior["jobs"] if j.get("job_id") == unit_id]
                validated, = proposed["jobs"]
                if len(old_jobs) == 1:
                    old = dict(old_jobs[0])
                    old["wave_id"] = validated.get("wave_id")
                    old["meta"] = {**old.get("meta", {}), "jobs_file": manifest}
                    matches = old == validated
                else:
                    matches = False
                if (not matches or prior.get("ok") is not True
                        or prior.get("adapter") != proposed["adapter"]
                        or prior.get("sources") != proposed["sources"]
                        or prior.get("project_id") not in ("", proposed["project_id"])):
                    return {"stage": "plan", "returncode": 2, "stderr": "已有计划与本单不兼容，保留原计划待核对"}
        if plan_proc.returncode != 0:
            return {"stage": "plan", "returncode": plan_proc.returncode,
                    "stdout": plan_proc.stdout[-2000:], "stderr": plan_proc.stderr[-2000:]}
        if not self._dispatch_allowed(profile, unit_id):
            return {"stage": "cancelled"}
        run_proc = subprocess.run(run_cmd, capture_output=True, text=True,
                                  encoding="utf8", errors="replace", check=False)
        return {"stage": "run", "returncode": run_proc.returncode,
                "stdout": run_proc.stdout[-2000:], "stderr": run_proc.stderr[-2000:]}

    def _prepare_flow_commands(self, item, config):
        uid = item["unit_id"]
        profile = item["flow_profile"]
        batch = _safe(self.paths.batches_dir, item["batch_dir"], self.paths.batches_dir)
        project_id = item.get("flow_project_id")
        desk = read_json(self.paths.handoff_dir / "p2_desk_config.json", {})
        if desk.get("image_backend") not in (None, "", "flow"):
            raise ValueError("交付台已锁定其他生图后端")
        for name in ("p2_backend.json", "finalize_receipt.json", "codex_bridge_ledger.json", "batch_state.json"):
            record = read_json(_safe(batch, name, batch), {})
            if name == "finalize_receipt.json" and (batch / name).is_file() and record.get("ok", True) is not False:
                raise ValueError("批次已有封板回执")
            backend = record.get("backend_used") or record.get("backend")
            if backend in {"codex", "local"} or name == "codex_bridge_ledger.json" and (batch / name).exists():
                raise ValueError("批次已绑定其他生图后端")
        source = _safe(batch, item["jobs_file"], batch)
        manifest = read_json(source)
        meta = manifest if isinstance(manifest, dict) else {}
        jobs = meta.get("jobs") if isinstance(manifest, dict) else manifest
        matches = [j for j in jobs if (j.get("unit") or j.get("unit_id")) == uid]
        if len(matches) != 1 or "," in uid or uid.startswith("-") or uid.strip() != uid:
            raise ValueError("Flow 清单必须唯一匹配可独立派发的单元")
        original = matches[0]
        request = item.get("redraw_request") if item["remedy_count"] else None
        if item["remedy_count"] and not request:
            raise ValueError("补救轮次缺少独立派发请求，请核对历史记录")
        if request:
            work_dir = _safe(batch, request["state_dir"], batch)
            cand_dir = _safe(batch, request["candidate_dir"], batch)
            project_id = request.get("flow_project_id") or project_id
        else:
            cand_dir = _safe(batch, item["output_dir"], batch)
            if item.get("flow_work_dir"):
                work_dir = _safe(self.paths.batches_dir, item["flow_work_dir"], self.paths.batches_dir)
            else:
                tag = hashlib.sha256(repr((profile, project_id, item.get("intake_plan"),
                                           item.get("flow_slice_index"))).encode()).hexdigest()[:24]
                work_dir = _safe(batch, batch / f"_flow_ap_{tag}_work", batch)
        request = request or {}
        prompt = _safe(batch, request.get("prompt_path") or item["prompt_path"], self.paths.project_dir)
        refs = [_safe(batch, ref, self.paths.project_dir)
                for ref in request.get("reference_paths") or item["refs"]]
        # Star-Anchor locking: for non-remedy same-shot units, bind Image 2 to the finalized 9:16 camera anchor (hop=1)
        if not request and (item.get("camera_anchor_unit_id") or item.get("camera_anchor_path")):
            anchor_uid = item.get("camera_anchor_unit_id")
            if anchor_uid != uid:
                anchor_path, anchor_ready = self._resolve_upstream_png(
                    self._read(),
                    unit_id=anchor_uid,
                    rel_path=item.get("camera_anchor_path"),
                )
                if anchor_ready and anchor_path and anchor_path.is_file() and len(refs) >= 2:
                    ref1_norm = str(refs[1]).replace("\\", "/")
                    if "场景参考/" in ref1_norm or ref1_norm.endswith("_母图.png") or ref1_norm.endswith("_首帧.png") or ref1_norm.endswith("_尾帧.png"):
                        refs[1] = anchor_path
        if not prompt.is_file() or not all(ref.is_file() for ref in refs):
            raise ValueError("提示词或参考图缺失")
        job = {k: original[k] for k in ("aspect_ratio", "remake_profile", "flow_model", "thinking_level", "priority",
                                         "reference_entities", "reference_entity_names") if k in original}
        remake_profile = job.get("remake_profile") or item.get("remake_profile") or meta.get("remake_profile")
        if remake_profile and "remake_profile" not in job:
            job["remake_profile"] = remake_profile
        resolved_aspect = job.get("aspect_ratio") or item.get("aspect_ratio") or meta.get("aspect_ratio")
        if not resolved_aspect and remake_profile:
            try:
                resolved_aspect = infer_aspect_for_profile(remake_profile)
            except ValueError:
                resolved_aspect = None
        if resolved_aspect and "aspect_ratio" not in job:
            job["aspect_ratio"] = resolved_aspect
        job.update(unit=uid, count=4, attempt="补救" if request else "初始", output_dir=str(cand_dir),
                   prompt_file=str(prompt), reference_images=[str(ref) for ref in refs])
        wrapper = {k: meta[k] for k in ("wave", "aspect_ratio", "remake_profile", "thinking_level") if k in meta}
        if resolved_aspect and "aspect_ratio" not in wrapper:
            wrapper["aspect_ratio"] = resolved_aspect
        if remake_profile and "remake_profile" not in wrapper:
            wrapper["remake_profile"] = remake_profile
        wrapper.update(batch_id=item["batch_id"], jobs=[job])
        for name in ("flow_image_plan.json", "flow_image_state.json", "flow_image_state.lock",
                     "flow_image_log.jsonl", "flow_image_progress.md", "images", "pick_grids", "qc_review"):
            _safe(work_dir, name, work_dir)
        state = read_json(work_dir / "flow_image_state.json", {})
        owners = {v for v in (state.get("flow_profile"), state.get("profile")) if v}
        owners.update(j["profile"] for j in state.get("jobs", {}).values() if j.get("profile"))
        if owners - {profile} or project_id and state.get("flow_project_id") not in (None, "", project_id):
            raise ValueError("工作目录已绑定其他账号或项目")
        work_dir.mkdir(parents=True, exist_ok=True)
        jobs_file = work_dir / ("unit_remedy_jobs.json" if request else "unit_jobs.json")
        write_json_atomic(jobs_file, wrapper)
        plan_cmd = [
            sys.executable, "-B", "-X", "utf8", str(FLOW_RUNNER), "plan",
            "--adapter", "video-recreation-p2",
            "--jobs-file", str(jobs_file),
            "--work-dir", str(work_dir),
            "--count", "4",
            "--profile", profile,
            "--fallback-policy", "strict",
        ]
        run_cmd = [
            sys.executable, "-B", "-X", "utf8", str(FLOW_RUNNER), "run",
            "--work-dir", str(work_dir),
            "--profile", profile,
            "--session-mode", "daemon",
            "--browser-engine", "playwright",
            "--jobs", uid,
        ]
        if project_id:
            plan_cmd.extend(["--project-id", str(project_id)])
            run_cmd.extend(["--project-id", str(project_id)])
        if config.get("pace", "conservative_v21") == "conservative_v21":
            run_cmd.extend(CONSERVATIVE_V21_FLAGS)
        return work_dir, plan_cmd, run_cmd

    def _pause_account(self, uid, profile, code, reason, *, receipt=None):
        with self._edit() as data:
            account = data["accounts"].setdefault(profile, {"enabled": True})
            row = data["units"][uid]
            if account.get("local_stop") or row["status"] not in {"GENERATING", "WAITING_CANDIDATES"}:
                return
            if (receipt and row["status"] == "WAITING_CANDIDATES"
                    and row.get("confirmed_pause_receipt") == receipt):
                return
            existing = account.get("local_pause")
            if existing and receipt:
                if existing["unit_id"] == uid:
                    existing["receipt"] = receipt
                return
            if not self._set_slot(profile, uid, "pause", code=code):
                return
            account["local_pause"] = {"unit_id": uid, "exit_code": code, "reason": reason,
                                      "observed_at": utc_now_iso(), "receipt": receipt}
            row.update(status="WAITING_CANDIDATES", observed_exit_code=code)
            row.pop("owner_pid", None)
        self.notifier.notify("quota", f"账号 {profile} 已暂停派单待人工确认。{reason}",
                             unit_id=uid, dedup_key=f"flow-pause:{profile}:{uid}:{code}")

    def _generate_unit(self, item, config):
        uid = item["unit_id"]
        profile = item["flow_profile"]
        cancelled = False
        try:
            if not self._dispatch_allowed(profile, uid):
                cancelled = True
                return
            work_dir, plan_cmd, run_cmd = self._prepare_flow_commands(item, config)
            daemon_res = self.daemon_manager.ensure_daemon(
                profile, browser_engine="playwright", idle_timeout_sec=1500
            )
            if not daemon_res.get("ok"):
                status = daemon_res.get("status")
                reason = sanitize_text(daemon_res.get("reason") or "热会话不可用")
                if status == "COOLDOWN":
                    self._pause_account(uid, profile, daemon_res.get("exit_code") or 42, reason)
                    return
                if status == "BLOCKED":
                    self._stop_observation(uid, FlowObservationError(
                        reason, code=daemon_res.get("exit_code") or 43, profile=profile),
                        expected_status="GENERATING")
                    return
                with self._edit() as data:
                    data["units"][uid].update(status="STOPPED", error=f"热会话启动失败：{reason}")
                    data["units"][uid].pop("owner_pid", None)
                self.notifier.notify("error", f"账号 {profile} 热会话启动失败：{reason}", unit_id=uid)
                return

            if item["remedy_count"] == 0 and not item.get("flow_work_dir"):
                with self._edit() as data:
                    data["units"][uid]["flow_work_dir"] = str(work_dir)
                    for other in data["units"].values():
                        if (other.get("flow_profile") == profile
                                and other.get("intake_plan") == item.get("intake_plan")
                                and other.get("flow_slice_index") == item.get("flow_slice_index")
                                and not other.get("flow_work_dir")):
                            other["flow_work_dir"] = str(work_dir)

            with _file_lock(_safe(work_dir, ".p2_flow_writer.lock", work_dir), wait_for_writer=True):
                if not self._dispatch_allowed(profile, uid):
                    cancelled = True
                    return
                res = self.flow_executor(plan_cmd, run_cmd, profile=profile, unit_id=uid, work_dir=work_dir)
            if res.get("stage") == "cancelled":
                cancelled = True
                return
            rc = int(res.get("returncode", 1))
            if rc in (0, 49):
                state_doc = read_json(work_dir / "flow_image_state.json", {})
                entry = (state_doc.get("jobs") or {}).get(uid) or {}
                _, minted_pid = _flow_owner(item, state_doc, entry, hard_stop=False) if entry else (None, None)
                with self._edit() as data:
                    row = data["units"][uid]
                    row["flow_completed_round"] = item["remedy_count"]
                    row["flow_run_exit"] = rc
                    if row["status"] == "GENERATING":
                        row["status"] = "WAITING_CANDIDATES"
                        row.pop("owner_pid", None)
                    if minted_pid and item["remedy_count"] == 0:
                        if not row.get("flow_project_id"):
                            row["flow_project_id"] = minted_pid
                        for other in data["units"].values():
                            if (other.get("flow_profile") == profile
                                    and other.get("intake_plan") == item.get("intake_plan")
                                    and other.get("flow_slice_index") == item.get("flow_slice_index")
                                    and other.get("flow_work_dir") == str(work_dir)
                                    and not other.get("flow_project_id")):
                                other["flow_project_id"] = minted_pid
                return
            if rc in STOP_CODES:
                self._stop_observation(
                    uid,
                    FlowObservationError(
                        f"Flow 生图硬停止（退出码 {rc}），零自动重试且不跨号转移，请人工核查",
                        code=rc, profile=profile,
                    ), expected_status="GENERATING",
                )
                return
            if rc in {42, 46}:
                reason = f"Flow 返回退出码 {rc}（节奏或模型配额上限），已暂停该账号待人工确认恢复"
                state_path = work_dir / "flow_image_state.json"
                document = read_json(state_path, {})
                recorded = document.get("jobs", {}).get(uid)
                stamp = None
                if recorded and _flow_exit_code(recorded, state_path, uid) == rc:
                    _flow_owner(item, document, recorded, hard_stop=True)
                    stamp = _pause_receipt(state_path, uid, recorded)
                self._pause_account(uid, profile, rc, reason, receipt=stamp)
                return
            detail = sanitize_text(res.get("stderr") or res.get("stdout") or f"Flow 退出码 {rc}")[-400:]
            with self._edit() as data:
                data["units"][uid].update(status="STOPPED", error=f"Flow 执行失败（退出码 {rc}）：{detail}")
                data["units"][uid].pop("owner_pid", None)
            self.notifier.notify("error", f"{uid} Flow 生图失败（退出码 {rc}）：{detail}", unit_id=uid)
        except Exception as exc:
            self._halt(uid, exc)
        finally:
            # No submission took place if a live control revoked the claim before run.
            if cancelled:
                with self._edit() as data:
                    row = data["units"][uid]
                    if row["status"] == "GENERATING" and row.get("flow_claim") == item.get("flow_claim"):
                        row["status"] = "WAITING_CANDIDATES"
                        row.pop("owner_pid", None)
            if self._read()["units"][uid]["status"] != "GENERATING":
                self._set_slot(profile, uid, "release", claim=item.get("flow_claim"))
            with self.lock:
                self.gen_profiles.discard(profile)
            self.wake.set()

    def _gen_done(self, future):
        with self.lock:
            self.gen_futures.discard(future)
        self.wake.set()
        future.result()

    def _batch_run(self, command, *args):
        proc = subprocess.run([sys.executable, "-B", str(BATCH_OPS), command, *args],
                              capture_output=True, text=True, encoding="utf8",
                              errors="replace", check=False)
        if proc.returncode:
            raise RuntimeError(f"{command} 退出码 {proc.returncode} {sanitize_text(proc.stderr[-600:])}")

    def _artifacts(self, item, *, dispatch=False):
        uid = item["unit_id"]
        batch = _safe(self.paths.batches_dir, item["batch_dir"], self.paths.batches_dir)
        out = _safe(batch, item.get("output_dir") or uid, batch)
        remedy = item["remedy_count"] > 0
        # Prefer the runner's exact unit, candidate indices and media binding.
        found = []
        needs_four = item.get("flow_completed_round") == item["remedy_count"] and item.get("flow_run_exit") == 49
        deferred = False
        state_files = list(sorted(batch.glob("*/flow_image_state.json")))
        if (batch / "flow_image_state.json").is_file():
            state_files.append(batch / "flow_image_state.json")
        extra_work = item.get("flow_work_dir")
        if extra_work:
            try:
                extra_state = _safe(self.paths.batches_dir, Path(extra_work) / "flow_image_state.json", self.paths.batches_dir)
                if extra_state.is_file() and extra_state not in state_files:
                    state_files.append(extra_state)
            except ValueError:
                pass
        confirmed_defer = False
        for filename in state_files:
            doc = read_json(_safe(self.paths.batches_dir, filename, self.paths.batches_dir))
            if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict):
                continue
            request = item.get("redraw_request") or {}
            dedicated = request.get("state_dir") == str(filename.parent)
            if remedy and item["remedy_count"] > 1 and request and not dedicated:
                continue
            key, entry = find_flow_job_entry(doc["jobs"], uid, 2 if remedy else 1)
            revision_key = f"{uid}_remedy{item['remedy_count']}"
            if remedy and revision_key in doc["jobs"]:
                key, entry = revision_key, doc["jobs"][revision_key]
            if not entry:
                continue
            if remedy and key == uid and "remedy" not in filename.parent.name:
                continue
            code = _flow_exit_code(entry, filename, key)
            profile, pid = _flow_owner(item, doc, entry, hard_stop=code in STOP_CODES)
            if dispatch and code in {42, 46}:
                stamp = _pause_receipt(filename, key, entry)
                if item.get("confirmed_pause_receipt") == stamp:
                    confirmed_defer = True
                    continue
                error = FlowObservationError("Flow 配额或节奏受限，待人工确认", code=code, profile=profile)
                error.receipt = stamp
                raise error
            if code == 42:
                deferred = True
                continue
            if code == 46:
                raise FlowObservationError("生成模型配额不足，请人工处理", code=code, profile=profile)
            needs_four |= code == 49
            if code in STOP_CODES:
                raise FlowObservationError(f"Flow 已停止，退出码 {code}，请人工核验",
                                           code=code, profile=profile)
            if entry.get("status") == "FAILED" and code not in (0, 49):
                raise FlowObservationError("生成端报告失败，请核对该镜头的本地回执", code=code)
            if entry.get("status") == "IN_FLIGHT_UNCERTAIN":
                return _OBSERVE_ONLY
            candidates = []
            for index, candidate in enumerate(entry.get("candidates") or [], 1):
                if isinstance(candidate, str):
                    candidate = {"local_path": candidate}
                raw = candidate.get("local_path") or candidate.get("path")
                if not raw:
                    continue
                fp = _safe(batch, raw, out if dispatch else self.paths.project_dir)
                if fp.is_file():
                    candidates.append((int(candidate.get("index", index)),
                                       str(fp), candidate.get("media_id")))
            candidates.sort()
            if dispatch and (candidates or entry.get("status") in {"DONE", "UPSCALED"}) and len(candidates) != 4:
                raise FlowObservationError("Flow 候选未齐，请人工核对已有提交")
            if [c[0] for c in candidates] == [1, 2, 3, 4]:
                root_project = doc.get("flow_project_id")
                tiles = entry.get("project_tiles_snapshot")
                if root_project and pid == root_project:
                    tiles = doc.get("flow_project_tiles", tiles)
                found.append({"candidate_paths": [c[1] for c in candidates],
                              "media_ids": [c[2] for c in candidates], "flow_key": key,
                              "flow_state": str(filename), "flow_project_id": pid,
                              "flow_profile": profile, "project_tiles_snapshot": tiles,
                              "stale_media_ids": (doc.get("stale_media_uuids") or {}).get(pid, [])})
        if len(found) > 1:
            raise ValueError(f"{uid} 的四候选来源存在歧义")
        if found:
            payload = found[0]
        elif confirmed_defer:
            return None
        elif deferred:
            return _OBSERVE_ONLY
        else:
            # The worker publishes numbered siblings. Do not mix different rounds.
            directories = [out / "补救" if remedy else out]
            request = item.get("redraw_request") or {}
            if remedy and request:
                scoped = _safe(out, request["candidate_dir"], out)
                directories = [scoped] + (directories if item["remedy_count"] == 1 else [])
            groups = []
            for directory in directories:
                if dispatch and any(directory.glob(".flow_raw_*")):
                    deferred = True
                for first in sorted(directory.glob(".flow_raw_*_1.jpg")):
                    siblings = [first.with_name(first.name[:-5] + str(i) + ".jpg")
                                for i in range(1, 5)]
                    if all(p.is_file() for p in siblings):
                        groups.append([str(_safe(directory, p, batch)) for p in siblings])
            if len(groups) > 1:
                raise ValueError(f"{uid} 存在多组同轮候选")
            if not groups:
                if needs_four:
                    raise FlowObservationError("Flow 返回 49，缺少完整四候选，待人工复核", code=49)
                return _OBSERVE_ONLY if deferred else None
            payload = {"candidate_paths": groups[0], "media_ids": [None] * 4,
                       "flow_state": None, "project_tiles_snapshot": None}
        if len(set(payload["candidate_paths"])) != 4:
            raise ValueError("四候选路径重复")
        if needs_four:
            from PIL import Image

            for candidate in payload["candidate_paths"]:
                try:
                    with Image.open(candidate) as image:
                        image.load()
                except (OSError, ValueError, Image.DecompressionBombError) as exc:
                    raise FlowObservationError("Flow 返回 49，候选图无法解码，待人工复核", code=49) from exc
        payload["hashes"] = [sha256_file(Path(p)) for p in payload["candidate_paths"]]
        if payload["hashes"] == item.get("last_hashes"):
            request = item.get("redraw_request") or {}
            scoped = request.get("candidate_dir")
            if not scoped or not all(Path(p).parent == Path(scoped) for p in payload["candidate_paths"]):
                return None
        return payload

    def _norm_rel(self, value):
        return str(value or "").replace("\\", "/").strip()

    def _resolve_upstream_png(self, data, *, unit_id=None, rel_path=None):
        """Return (resolved_path, is_ready) for an upstream unit or episode-relative PNG."""
        units = data.get("units") or {}
        if unit_id and unit_id in units:
            src = units[unit_id]
            if src.get("status") in {"SAVED", "FINALIZED"} and src.get("final_png_path"):
                fp = _safe(self.paths.project_dir, src["final_png_path"], self.paths.project_dir)
                if fp.is_file() and fp.stat().st_size > 0:
                    return fp, True
            return None, False
        norm_rel = self._norm_rel(rel_path)
        if norm_rel:
            for other_uid, other in units.items():
                if self._norm_rel(other.get("target_path")) == norm_rel:
                    return self._resolve_upstream_png(data, unit_id=other_uid)
            fp = _safe(self.paths.project_dir, norm_rel, self.paths.project_dir)
            if fp.is_file() and fp.stat().st_size > 0:
                return fp, True
        return None, False

    def _is_deferred_cross_wave_reuse(self, data, unit, target_wave):
        """True if `unit` is a lower-wave chained reuse frame waiting on a >= target_wave producer."""
        if not unit.get("reuse_prev_end"):
            return False
        src_uid = unit.get("reuse_source_unit_id")
        if src_uid and src_uid in data.get("units", {}):
            return data["units"][src_uid].get("wave", 0) >= target_wave
        src_path = self._norm_rel(unit.get("reuse_source_path"))
        if src_path:
            for other in data.get("units", {}).values():
                if self._norm_rel(other.get("target_path")) == src_path:
                    return other.get("wave", 0) >= target_wave
        return False

    def _dependencies_ready(self, data, item):
        uid = item["unit_id"]
        if item.get("reuse_prev_end"):
            _, ready = self._resolve_upstream_png(
                data,
                unit_id=item.get("reuse_source_unit_id"),
                rel_path=item.get("reuse_source_path"),
            )
            if not ready:
                return False
        anchor_uid = item.get("camera_anchor_unit_id")
        anchor_path = item.get("camera_anchor_path")
        if (anchor_uid and anchor_uid != uid) or (anchor_path and self._norm_rel(anchor_path) != self._norm_rel(item.get("target_path"))):
            _, ready = self._resolve_upstream_png(data, unit_id=anchor_uid, rel_path=anchor_path)
            if not ready:
                return False
        for dep in item.get("depends_on") or []:
            norm_dep = self._norm_rel(dep)
            if not norm_dep or norm_dep == self._norm_rel(item.get("target_path")):
                continue
            for other_uid, other in data.get("units", {}).items():
                if other_uid == uid:
                    continue
                if other_uid == norm_dep or self._norm_rel(other.get("target_path")) == norm_dep:
                    _, ready = self._resolve_upstream_png(data, unit_id=other_uid)
                    if not ready:
                        return False
        return True

    def _save_reused_unit(self, uid, src_uid, src_path):
        """Zero-cost bit-for-bit reuse of a finalized previous tail frame for a chained start frame."""
        from PIL import Image
        import shutil
        from .p2_asset_ledger import P2AssetLedger, convert_jpg_to_true_png

        row = self._read()["units"][uid]
        batch = _safe(self.paths.batches_dir, row["batch_dir"], self.paths.batches_dir)
        jobs_file = _safe(batch, row["jobs_file"], batch)
        batch_out = _safe(batch, row.get("output_dir") or uid, batch)
        src = _safe(self.paths.project_dir, src_path, self.paths.project_dir)
        if not src.is_file() or src.stat().st_size <= 0:
            raise RuntimeError(f"链式复用源图不存在：{src}")
        with Image.open(src) as image:
            image.load()
            fmt = (image.format or "").upper()
        src_sha = sha256_file(src)
        staged = self._unit_path(uid, "selected.png")
        staged.parent.mkdir(parents=True, exist_ok=True)
        if fmt == "PNG":
            shutil.copyfile(src, staged)
        else:
            convert_jpg_to_true_png(src, staged)
        self.batch_runner("save-unit", "--jobs-file", str(jobs_file), "--unit", uid,
                          "--tool-png", str(staged))
        receipt = read_json(batch_out / "result.json", {})
        if not receipt.get("png") or receipt.get("status") == "FAIL_NON_WHITE_BG":
            raise RuntimeError("链式复用缺少通过归位校验的 save-unit 回执")
        final = _safe(batch_out, receipt["png"], batch_out)
        if sha256_file(final).lower() != str(receipt.get("png_sha256", "")).lower():
            raise RuntimeError("链式复用 save-unit 回执 PNG 摘要不匹配")
        P2AssetLedger(self.paths).record_unit_selection(
            uid, batch_id=row["batch_id"], wave=row["wave"],
            selected_source=f"复用 {src_uid or src.stem}",
            pick_index=1, final_png_path=final, raw_candidate_path=src, selected_media_id=None,
            flow_profile=row.get("flow_profile"), flow_project_id=row.get("flow_project_id"),
            project_tiles_snapshot=row.get("project_tiles_snapshot"),
            stale_media_ids=row.get("stale_media_ids", []))
        with self._edit() as live:
            live["units"][uid].update(
                status="SAVED",
                saved_attempt="复用",
                reused_from_unit_id=src_uid or src.stem,
                reused_source_sha256=src_sha,
                final_png_path=str(final),
            )
        self._contact(row["batch_id"])

    def tick(self):
        data = self._read()
        if data["config"]["watch_inbox"] and self.inbox is None:
            from .p2_pack_ingest import InboxWatcher

            self.inbox = InboxWatcher(self.paths, self.ingest)
            self.inbox.start()
        if self.inbox and not data["config"]["watch_inbox"]:
            self.inbox.stop()
            self.inbox = None
        if data["paused"]:
            return
        for uid, item in data["units"].items():
            if self.stop.is_set():
                break
            if item["status"] != "WAITING_CANDIDATES":
                continue
            if any(other["wave"] < item["wave"] and other["status"] != "FINALIZED"
                   and not self._is_deferred_cross_wave_reuse(data, other, item["wave"])
                   for other in data["units"].values()):
                continue
            if not self._dependencies_ready(data, item):
                continue
            if item.get("reuse_prev_end"):
                src_path, ready = self._resolve_upstream_png(
                    data,
                    unit_id=item.get("reuse_source_unit_id"),
                    rel_path=item.get("reuse_source_path"),
                )
                if ready and src_path is not None:
                    try:
                        self._save_reused_unit(uid, item.get("reuse_source_unit_id"), src_path)
                    except Exception as exc:
                        self._halt(uid, exc)
                        return
                continue
            owner = data["accounts"].get(item.get("flow_profile"), {})
            if owner.get("local_stop") or not owner.get("enabled", True):
                continue
            with self.lock:
                qc_busy = len(self.futures) >= data["config"]["qc_concurrency"]
            try:
                dispatch = bool(item.get("flow_profile") and (data["config"].get("auto_generate")
                                or owner.get("local_pause") or item.get("flow_claim")))
                payload = self._artifacts(item, dispatch=dispatch)
            except FlowObservationError as exc:
                if dispatch and exc.code in {42, 46} and exc.profile:
                    self._pause_account(uid, exc.profile, exc.code, str(exc), receipt=exc.receipt)
                    continue
                self._stop_observation(uid, exc)
                if exc.code in STOP_CODES and not exc.profile:
                    return
                continue
            except Exception as exc:
                self._halt(uid, exc)
                return
            if payload is _OBSERVE_ONLY:
                continue
            if payload is None:
                if item.get("flow_completed_round") == item["remedy_count"]:
                    self._stop_observation(uid, FlowObservationError("Flow 已返回，缺少完整四候选，请人工对账"))
                    continue
                profile = item.get("flow_profile")
                if not (data["config"].get("auto_generate") and profile) or owner.get("local_pause"):
                    continue
                with self.lock:
                    if profile in self.gen_profiles:
                        continue
                    self.gen_profiles.add(profile)
                claimed = False
                try:
                    with self._edit() as live:
                        row = live["units"][uid]
                        live_owner = live["accounts"].get(profile, {})
                        if (live["paused"] or not live["config"].get("auto_generate")
                                or row["status"] != "WAITING_CANDIDATES"
                                or row["remedy_count"] != item["remedy_count"]
                                or row.get("flow_completed_round") == row["remedy_count"]
                                or any(u["status"] == "GENERATING" and u.get("flow_profile") == profile
                                       for u in live["units"].values())
                                or live_owner.get("local_stop") or live_owner.get("local_pause")
                                or not live_owner.get("enabled", True)):
                            continue
                        claim = uuid.uuid4().hex
                        if not self._set_slot(profile, uid, "generate", claim=claim):
                            continue
                        row.update(status="GENERATING", owner_pid=os.getpid(), flow_claim=claim)
                        item_copy = copy.deepcopy(row)
                        claimed = True
                finally:
                    if not claimed:
                        with self.lock:
                            self.gen_profiles.discard(profile)
                if self.gen_pool is None:
                    self._generate_unit(item_copy, data["config"])
                else:
                    with self.lock:
                        future = self.gen_pool.submit(self._generate_unit, item_copy, data["config"])
                        self.gen_futures.add(future)
                        future.add_done_callback(self._gen_done)
                continue
            if qc_busy:
                continue
            with self._edit() as live:
                row = live["units"][uid]
                owner = live["accounts"].get(payload.get("flow_profile") or row.get("flow_profile"), {})
                if (live["paused"] or row["status"] != "WAITING_CANDIDATES"
                        or row["remedy_count"] != item["remedy_count"] or owner.get("local_stop")
                        or not owner.get("enabled", True)):
                    continue
                row.update(payload, status="QC_RUNNING", owner_pid=os.getpid())
                item_copy = copy.deepcopy(row)
            if self.pool is None:
                self._review(item_copy, data["config"])
            else:
                with self.lock:
                    future = self.pool.submit(self._review, item_copy, data["config"])
                    self.futures.add(future)
                    future.add_done_callback(self._done)
        for uid, item in data["units"].items():
            if item["status"] == "SAVED" and data["batches"][item["batch_id"]]["status"] == "OPEN":
                self._contact(item["batch_id"])

    def _done(self, future):
        with self.lock:
            self.futures.discard(future)
        self.wake.set()
        future.result()

    def _review(self, item, config):
        uid = item["unit_id"]
        try:
            from .adapters.codex_sol_adapter import CodexSolQcAdapter, OpenAiQcAdapter
            from .p2_notifier import build_review_compare_sheet

            factory = CodexSolQcAdapter if config["qc_backend"] == "codex_sol" else OpenAiQcAdapter
            raw_model = config.get("qc_model")
            resolved_model = None if raw_model in (None, "", "gpt-6.2-astra") else raw_model
            adapter = self.qc_adapter or factory(max_concurrency=config["qc_concurrency"],
                model=resolved_model, reasoning_effort=config["qc_reasoning_effort"])
            request = item.get("redraw_request") or {}
            refs = [Path(p) for p in item["refs"]]
            if request.get("base_path"):
                base = _safe(self.paths.handoff_dir, request["base_path"], self.paths.handoff_dir)
                if sha256_file(base) != request["base_sha256"]:
                    raise ValueError("补救参考底图发生变化")
                if base not in refs:
                    refs.append(base)
            review_kwargs = {
                "project_dir": self.paths.project_dir,
                "prompt_path": Path(request.get("prompt_path") or item["prompt_path"]),
                "ref_paths": refs,
                "candidate_paths": [Path(p) for p in item["candidate_paths"]],
                "characters": item.get("visible_characters"),
                "expected_count": item.get("exact_person_count"),
            }
            try:
                sig = inspect.signature(adapter.review)
                params = sig.parameters
                accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            except (TypeError, ValueError):
                params, accepts_var_kw = {}, False
            if item.get("aspect_ratio") is not None and (accepts_var_kw or "aspect_ratio" in params):
                review_kwargs["aspect_ratio"] = item["aspect_ratio"]
            if item.get("remake_profile") is not None and (accepts_var_kw or "remake_profile" in params):
                review_kwargs["remake_profile"] = item["remake_profile"]
            review = _redact(adapter.review(uid, **review_kwargs))
            if review.get("unit_id") != uid:
                raise ValueError("审图返回单元编号不一致")
            with self._edit() as data:
                row = data["units"][uid]
                row["review"] = review
                if review["verdict"] == "PASS":
                    row.update(status="SAVING", pick_index=review["recommended_index"])
                elif review["verdict"] == "REMEDY" and row["remedy_count"] == 0:
                    remedy = review.get("remedy_plan") or {}
                    self._redraw(row, remedy.get("prompt_patch_en", ""), remedy.get("keep_base_index"),
                                 origin="auto_qc", mode=remedy.get("mode"))
                    return
                else:
                    row["status"] = "BUILDING_REVIEW"
            if review["verdict"] == "PASS":
                self._save(uid)
                return
            sheet = self._unit_path(uid, "review.png")
            build_review_compare_sheet(item["refs"], item["candidate_paths"], sheet, title=uid)
            with self._edit() as data:
                data["units"][uid].update(status="NEEDS_USER_REVIEW", compare_sheet=str(sheet))
            self.notifier.notify_review(uid, review["candidates"], image_path=sheet,
                                        recommended_index=review["recommended_index"])
        except Exception as exc:
            self._halt(uid, exc)

    def _unit_path(self, uid, name):
        key = hashlib.sha256(uid.encode("utf8")).hexdigest()
        return self.paths.handoff_dir / "p2_autopilot" / key / name

    def _candidate_binding(self, batch, row, index, raw, media):
        state_file = _safe(self.paths.batches_dir, row["flow_state"], self.paths.batches_dir)
        flow = read_json(state_file)
        entry = flow["jobs"][row["flow_key"]]
        profile = entry.get("profile") or flow.get("flow_profile") or flow.get("profile")
        project = entry.get("project_id") or flow.get("flow_project_id")
        if (profile, project) != (row.get("flow_profile"), row.get("flow_project_id")):
            raise RuntimeError("Flow 账号或项目在审图后发生变化")
        matches = []
        for pos, candidate in enumerate(entry.get("candidates") or [], 1):
            if isinstance(candidate, str):
                candidate = {"local_path": candidate}
            if int(candidate.get("index", pos)) == index:
                value = candidate.get("local_path") or candidate.get("path")
                matches.append((_safe(batch, value, self.paths.project_dir), candidate.get("media_id")))
        if matches != [(raw, media)]:
            raise RuntimeError("Flow 候选映射在审图后发生变化")
        return state_file, flow, entry

    def _redraw(self, row, instruction, keep, *, origin="human", mode=None):
        from .common import write_text_atomic

        if keep is not None and (type(keep) is not int or not 1 <= keep <= 4):
            raise ValueError("保留底图编号应为 1 至 4")
        if not isinstance(instruction, str):
            raise ValueError("修改意见须为文本")
        uid = row["unit_id"]
        batch = _safe(self.paths.batches_dir, row["batch_dir"], self.paths.batches_dir)
        output = _safe(batch, row.get("output_dir") or uid, batch)
        revision = row["remedy_count"] + 1
        round_name = f"round_{revision:04d}"
        request_dir = _safe(self.paths.handoff_dir, self._unit_path(uid, round_name), self.paths.handoff_dir)
        prompt_path = request_dir / "完整提示词.txt"
        original = _safe(batch, row["prompt_path"], self.paths.project_dir)
        if keep and row.get("redraw_request"):
            original = _safe(self.paths.handoff_dir, row["redraw_request"]["prompt_path"], self.paths.handoff_dir)
        text = original.read_text(encoding="utf-8-sig").rstrip()
        instruction = sanitize_text(instruction).strip()
        if instruction:
            text += "\n\n" + instruction
        base = None
        media = None
        if keep:
            base = _safe(batch, row["candidate_paths"][keep - 1], self.paths.project_dir)
            if sha256_file(base) != row["hashes"][keep - 1]:
                raise ValueError("保留的候选文件已发生变化")
            # Keep a local revision reference if the producer reuses its output filenames.
            from shutil import copyfile

            request_dir.mkdir(parents=True, exist_ok=True)
            preserved = request_dir / ("base" + base.suffix.lower())
            temporary = request_dir / ".base.pending"
            try:
                copyfile(base, temporary)
                if sha256_file(temporary) != row["hashes"][keep - 1]:
                    raise ValueError("保留的候选文件在保存期间发生变化")
                os.replace(temporary, preserved)
            finally:
                temporary.unlink(missing_ok=True)
            media = row["media_ids"][keep - 1]
            if row.get("flow_state") and row.get("flow_profile") and row.get("flow_project_id") and media:
                _, flow, _ = self._candidate_binding(batch, row, keep, base, media)
                stale = (flow.get("stale_media_uuids") or {}).get(row["flow_project_id"], [])
                if str(media).casefold() in {str(value).casefold() for value in stale}:
                    media = None
            else:
                media = None
            base = preserved
        refs = [str(base)] if base else []
        refs.extend(p for p in row["refs"] if p not in refs)
        write_text_atomic(prompt_path, text + "\n")
        request = {
            "unit_id": uid, "revision": revision, "origin": origin,
            "mode": mode or ("局部修改" if keep else "整张重绘"), "instruction": instruction,
            "keep_base_index": keep, "base_path": str(base) if base else None,
            "base_sha256": row["hashes"][keep - 1] if keep else None, "base_media_id": media,
            "flow_profile": row.get("flow_profile"), "flow_project_id": row.get("flow_project_id"),
            "reference_paths": refs, "prompt_path": str(prompt_path),
            "candidate_dir": str(output / "补救" / round_name),
            "state_dir": str(batch / f"_flow_remedy_{hashlib.sha256(uid.encode()).hexdigest()[:16]}_{round_name}_work"),
        }
        write_json_atomic(request_dir / "redraw_request.json", request)
        row.update(status="WAITING_CANDIDATES", remedy_count=revision,
                   last_hashes=row["hashes"], redraw_instruction=instruction,
                   keep_base_index=keep, base_path=request["base_path"], base_media_id=media,
                   redraw_request=request)

    def decide_review(self, unit_id, action, *, pick_index=None, instruction="", keep_base_index=None):
        with self._edit() as data:
            row = data["units"].get(unit_id)
            if not row:
                raise ValueError("未知单元")
            if row["status"] != "NEEDS_USER_REVIEW":
                raise RuntimeError("该单元当前不在人工复核队列")
            if action == "redraw":
                self._redraw(row, instruction, keep_base_index)
            elif action == "pick":
                if type(pick_index) is not int or not 1 <= pick_index <= 4:
                    raise ValueError("候选编号应为 1 至 4")
                row.update(status="SAVING", owner_pid=os.getpid(), pick_index=pick_index,
                           human_reason=sanitize_text(instruction))
            else:
                raise ValueError("未知人工决定")
        if action == "pick":
            try:
                self._save(unit_id)
            except Exception as exc:
                self._halt(unit_id, exc)
                raise
        self.wake.set()
        return self.state()

    def _save(self, uid):
        from .p2_asset_ledger import P2AssetLedger, convert_jpg_to_true_png

        row = self._read()["units"][uid]
        i = row["pick_index"] - 1
        raw = _safe(self.paths.project_dir, row["candidate_paths"][i], self.paths.project_dir)
        if sha256_file(raw) != row["hashes"][i]:
            raise RuntimeError("候选文件在审图后发生变化")
        batch = _safe(self.paths.batches_dir, row["batch_dir"], self.paths.batches_dir)
        jobs_file = _safe(batch, row["jobs_file"], batch)
        if row.get("flow_state"):
            self._candidate_binding(batch, row, i + 1, raw, row["media_ids"][i])
        batch_out = _safe(batch, row.get("output_dir") or uid, batch)
        attempt = "补救" if row["remedy_count"] else "初始"
        if attempt == "补救":
            request = row.get("redraw_request") or {}
            prompt = _safe(self.paths.project_dir, request.get("prompt_path") or row["prompt_path"],
                           self.paths.project_dir).read_text(encoding="utf-8-sig")
            if not request and row.get("redraw_instruction"):
                prompt += "\n\n" + row["redraw_instruction"]
            refs = request.get("reference_paths") or row["refs"]
            base = request.get("base_path")
            if base and sha256_file(_safe(batch, base, self.paths.project_dir)) != request["base_sha256"]:
                raise RuntimeError("补救底图在选定后发生变化")
            revision = f"round_{row['remedy_count']:04d}"
            round_dir = self._unit_path(uid, revision)
            review_path = round_dir / "补救决定.json"
            write_json_atomic(review_path, {"remedies": {uid: {"full_prompt": prompt, "refs": refs,
                "processing": "保留所选候选局部修改" if row.get("keep_base_index") else "撤底图整张重绘",
                "reason": row.get("redraw_instruction") or row["review"]["summary_reason"]}}})
            # remedy-prep verifies the actual work window and publishes a batch-wide manifest.
            # Snapshot this unit while serialized so another revision cannot replace its job.
            with self.lock, _file_lock(self.lock_path):
                self.batch_runner("remedy-prep", "--batch-dir", str(batch), "--review-json", str(review_path))
                jobs = read_json(batch / "remedy_jobs.json")
                if not isinstance(jobs, list) or len(jobs) != 1 or jobs[0].get("unit") != uid:
                    raise RuntimeError("补救清单与单元不符")
                batch_out = _safe(batch_out, batch_out / "补救", batch_out)
                if (jobs[0].get("attempt") != attempt or
                        _safe(batch, jobs[0]["output_dir"], batch) != batch_out):
                    raise RuntimeError("补救清单与归位目录不符")
                token = hashlib.sha256(uid.encode()).hexdigest()[:16]
                jobs_file = batch / f"p2_remedy_{token}_{revision}.json"
                write_json_atomic(jobs_file, jobs)
            staged = round_dir / "selected.png"
        else:
            staged = self._unit_path(uid, "selected.png")
        staged.parent.mkdir(parents=True, exist_ok=True)
        convert_jpg_to_true_png(raw, staged)
        self.batch_runner("save-unit", "--jobs-file", str(jobs_file), "--unit", uid,
                          "--tool-png", str(staged))
        receipt = read_json(batch_out / "result.json", {})
        if not receipt.get("png") or receipt.get("status") == "FAIL_NON_WHITE_BG":
            raise RuntimeError("缺少通过归位校验的 save-unit 回执")
        final = _safe(batch_out, receipt["png"], batch_out)
        if attempt == "补救" and (receipt.get("attempt") != attempt or final.name != "补救.png"):
            raise RuntimeError("补救归位回执引用了错误轮次")
        if sha256_file(final).lower() != str(receipt.get("png_sha256", "")).lower():
            raise RuntimeError("save-unit 回执 PNG 摘要不匹配")
        mid = row["media_ids"][i]
        if row.get("flow_state"):
            state_file = _safe(self.paths.batches_dir, row["flow_state"], self.paths.batches_dir)
            writer = _safe(state_file.parent, ".p2_flow_writer.lock", state_file.parent)
            with _file_lock(writer, wait_for_writer=True), _selection_lock(state_file):
                state_file, flow, entry = self._candidate_binding(batch, row, i + 1, raw, mid)
                entry.update(selected_index=i+1, pick_index=i+1,
                             raw_candidate_sha256=row["hashes"][i], selected_media_id=mid)
                write_json_atomic(state_file, flow)
        P2AssetLedger(self.paths).record_unit_selection(
            uid, batch_id=row["batch_id"], wave=row["wave"], selected_source=f"候选 #{i+1}",
            pick_index=i+1, final_png_path=final, raw_candidate_path=raw, selected_media_id=mid,
            flow_profile=row.get("flow_profile"), flow_project_id=row.get("flow_project_id"),
            project_tiles_snapshot=row.get("project_tiles_snapshot"),
            stale_media_ids=row.get("stale_media_ids", []))
        with self._edit() as data:
            data["units"][uid].update(status="SAVED", saved_attempt=attempt, final_png_path=str(final))
        self._contact(row["batch_id"])

    def _contact(self, batch_id):
        data = self._read()
        rows = [r for r in data["units"].values() if r["batch_id"] == batch_id]
        if not rows or any(r["status"] not in {"SAVED", "FINALIZED"} for r in rows):
            return
        batch = _safe(self.paths.batches_dir, rows[0]["batch_dir"], self.paths.batches_dir)
        _, jobs = load_batch_jobs(batch)
        ids = {j.get("unit") or j.get("unit_id") for j in jobs}
        saved = {r["unit_id"] for r in rows}
        prior = self.ledger_state().get("units", {})
        if any(prior.get(uid, {}).get("status") not in {"SAVED", "FINALIZED"} for uid in ids - saved):
            return
        with self._edit() as live:
            if live["batches"][batch_id]["status"] != "OPEN":
                return
            live["batches"][batch_id].update(status="BUILDING_CONTACT", owner_pid=os.getpid())
        try:
            self.batch_runner("contact", "--batch-dir", str(batch))
            sheet = next((batch / n for n in ("源_初始_补救接触表.jpg", "源与初图接触表.jpg")
                          if (batch / n).is_file()), None)
            if sheet is None:
                raise RuntimeError("contact 未生成联系表")
            with self._edit() as live:
                live["batches"][batch_id].update(status="CONTACT_REVIEW", contact_path=str(sheet))
            self.notifier.notify("contact", f"{batch_id} 联系表待终检", image_path=sheet)
        except Exception as exc:
            with self._edit() as live:
                live["batches"][batch_id]["status"] = "STOPPED"
            self._halt(None, exc)

    def _review_batch(self, body):
        batch_id = body.get("batch_id")
        reason = sanitize_text(body.get("instruction", "")).strip()
        approved = body.get("approved")
        if type(approved) is not bool or not reason:
            raise ValueError("批次终检须填写结论与理由")
        with self._edit() as data:
            target = data["batches"].get(batch_id)
            if not target or target["status"] != "CONTACT_REVIEW":
                raise RuntimeError("该批次当前不在终检队列")
            target.update(status="FINALIZING" if approved else "STOPPED", contact_reason=reason,
                          owner_pid=os.getpid())
            if not approved:
                data.update(paused=True, error=reason)
        if not approved:
            self.notifier.notify("review", f"{batch_id} 终检未通过 {reason}")
            return
        try:
            rows = [r for r in data["units"].values() if r["batch_id"] == batch_id]
            batch = Path(rows[0]["batch_dir"])
            summary = read_json(batch / "审核总结.json", {})
            decisions = summary.get("units", {}) if isinstance(summary, dict) else {}
            if not isinstance(decisions, dict):
                decisions = {r["unit_id"]: r for r in decisions}
            for row in rows:
                pick = row["pick_index"]
                candidate = next(c for c in row["review"]["candidates"] if c["index"] == pick)
                decisions[row["unit_id"]] = {"status": "通过", "chosen": row.get("saved_attempt", "初始"),
                    "pick_index": pick, "reason": row.get("human_reason") or candidate["reason"]}
            _, jobs = load_batch_jobs(batch)
            required = {job.get("unit") or job.get("unit_id") for job in jobs}
            if any(not isinstance(decisions.get(uid), dict)
                   or decisions[uid].get("status") not in {"通过", "审核通过", "pass", "OK"}
                   or not str(decisions[uid].get("reason") or "").strip()
                   for uid in required):
                raise ValueError("终检缺少个别单元的通过结论与独立理由")
            target = batch / "autopilot_finalize_review.json"
            write_json_atomic(target, {"units": decisions, "contact_review": reason})
            self.batch_runner("finalize", "--batch-dir", str(batch),
                              "--summary-json", str(target), "--work-dir", str(self.paths.work_dir))
            if not (batch / "finalize_receipt.json").is_file():
                raise RuntimeError("finalize 未返回封板回执")
            ledger = self.ledger_sync()["units"]
            if any(ledger.get(uid, {}).get("status") != "FINALIZED" for uid in required):
                raise RuntimeError("封板回执与正式归位文件或审核分类不一致")
            with self._edit() as live:
                live["batches"][batch_id]["status"] = "FINALIZED"
                for row in rows:
                    live["units"][row["unit_id"]]["status"] = "FINALIZED"
            manifests = set(self.paths.batches_dir.glob("批次*/jobs.json"))
            if manifests and all((p.parent / "finalize_receipt.json").is_file() for p in manifests):
                self.notifier.notify("complete", f"{self.paths.episode} 全部批次已封板")
        except Exception as exc:
            with self._edit() as live:
                live["batches"][batch_id]["status"] = "STOPPED"
            self._halt(None, exc)
            raise

    def control(self, body):
        action = body.get("action")
        if action == "review_batch":
            self._review_batch(body)
        elif action == "rescan":
            self.wake.set()
        else:
            with self._edit() as data:
                if action in {"pause", "resume"}:
                    data["paused"] = action == "pause"
                elif action in {"config", "configure"}:
                    cfg = data["config"]
                    for key, values in {
                        "qc_backend": ("codex_sol", "openai_api"),
                        "pace": ("standard", "conservative_v21"),
                    }.items():
                        if key in body:
                            if body[key] not in values:
                                raise ValueError(f"无效设置 {key}")
                            cfg[key] = body[key]
                    if "qc_concurrency" in body:
                        count = body["qc_concurrency"]
                        if type(count) is not int or not 1 <= count <= 8:
                            raise ValueError("审图并发数须为 1 至 8 的整数")
                        cfg["qc_concurrency"] = count
                    if "watch_inbox" in body:
                        if type(body["watch_inbox"]) is not bool:
                            raise ValueError("watch_inbox 须为布尔值")
                        cfg["watch_inbox"] = body["watch_inbox"]
                    if "auto_generate" in body:
                        if type(body["auto_generate"]) is not bool:
                            raise ValueError("auto_generate 须为布尔值")
                        cfg["auto_generate"] = body["auto_generate"]
                elif action in {"account", "set_profile"}:
                    profile = body.get("profile")
                    if not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", profile) or type(body.get("enabled")) is not bool:
                        raise ValueError("无效账号或开关")
                    data["accounts"].setdefault(profile, {})["enabled"] = body["enabled"]
                elif action == "resume_account":
                    profile = body.get("profile")
                    if not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", profile):
                        raise ValueError("缺少有效账号名")
                    entry = data["accounts"].get(profile)
                    if entry is None:
                        raise ValueError("未登记的账号")
                    if entry.get("local_stop"):
                        raise RuntimeError("该账号处于熔断硬停状态，严禁自动恢复，须人工核查并重置账本")
                    pause = entry.pop("local_pause", None)
                    if pause:
                        self._set_slot(profile, pause["unit_id"], "resume")
                    if pause and pause.get("receipt"):
                        data["units"][pause["unit_id"]]["confirmed_pause_receipt"] = pause["receipt"]
                else:
                    raise ValueError("未知自动化控制操作")
        self.wake.set()
        return self.state()
