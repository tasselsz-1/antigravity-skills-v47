"""SQLite persistence layer compatible with legacy supervisor.db."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

ALLOWED_STAGES = frozenset(
    {
        "PENDING",
        "IN_PROGRESS",
        "READY_FOR_QC",
        "NEEDS_FIX",
        "DONE",
        "FAILED",
        "CANCELLED",
    }
)

ALLOWED_JOB_TYPES = frozenset(
    {
        "generic",
        "gpt_task",
        "vision_audit",
        "ext_collab",
        "historical_9x16",
        "libtv",
        "codex_sol",
        "worker_dispatch",
    }
)

ALLOWED_REVIEW_MODES = frozenset(
    {
        "web_vision_first",
        "api_vision_only",
        "text_only",
    }
)

_JOBS_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("job_type", "TEXT NOT NULL DEFAULT 'generic'"),
    ("work_dir", "TEXT NOT NULL DEFAULT ''"),
    ("episode_dir", "TEXT NOT NULL DEFAULT ''"),
    ("review_mode", "TEXT NOT NULL DEFAULT 'web_vision_first'"),
    ("require_review_gate", "INTEGER NOT NULL DEFAULT 0"),
    ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
    ("max_retries", "INTEGER NOT NULL DEFAULT 2"),
    ("last_heartbeat_at", "REAL NOT NULL DEFAULT 0"),
    ("verdict_json", "TEXT NOT NULL DEFAULT ''"),
)


class SupervisorStore:
    """Thread-safe SQLite store with automatic schema migration for legacy DBs."""

    def __init__(self, db_path: Path, static_client_id: str = "", static_client_secret: str = "") -> None:
        self.db_path = Path(db_path).resolve()
        self.static_client_id = static_client_id
        self.static_client_secret = static_client_secret
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=10000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS oauth_clients (
                    client_id TEXT PRIMARY KEY,
                    client_secret TEXT,
                    redirect_uris TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_codes (
                    code TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    code_challenge TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_tokens (
                    access_token TEXT PRIMARY KEY,
                    refresh_token TEXT UNIQUE,
                    client_id TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    stage TEXT NOT NULL DEFAULT 'PENDING',
                    needs_human_qc INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS step_runs (
                    run_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    step_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    response_json TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS review_logs (
                    review_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    review_type TEXT NOT NULL,
                    reviewer TEXT NOT NULL,
                    passed INTEGER NOT NULL,
                    gate_overridden INTEGER NOT NULL DEFAULT 0,
                    verdict_json TEXT NOT NULL,
                    artifact_path TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS kv_meta (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(jobs)").fetchall()
            }
            for col_name, col_def in _JOBS_EXTRA_COLUMNS:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE jobs ADD COLUMN {col_name} {col_def}")

            if self.static_client_id:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO oauth_clients (client_id, client_secret, redirect_uris, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (self.static_client_id, self.static_client_secret, json.dumps(["*"]), time.time()),
                )

    # ===== KV Meta =====
    def get_meta(self, key: str, default: Any = None) -> Any:
        with self.connect() as conn:
            row = conn.execute("SELECT v FROM kv_meta WHERE k = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["v"])
        except json.JSONDecodeError:
            return row["v"]

    def set_meta(self, key: str, value: Any) -> None:
        now = time.time()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO kv_meta (k, v, updated_at)
                VALUES (?, ?, ?)
                """,
                (key, json.dumps(value, ensure_ascii=False), now),
            )

    # ===== Jobs =====
    def upsert_job(
        self,
        *,
        job_id: str,
        title: str,
        payload: dict[str, Any],
        job_type: str = "generic",
        work_dir: str = "",
        episode_dir: str = "",
        review_mode: str = "web_vision_first",
        require_review_gate: bool = False,
        max_retries: int = 2,
        stage: str = "PENDING",
    ) -> dict[str, Any]:
        if job_type not in ALLOWED_JOB_TYPES:
            job_type = "generic"
        if review_mode not in ALLOWED_REVIEW_MODES:
            review_mode = "web_vision_first"
        if stage not in ALLOWED_STAGES:
            stage = "PENDING"
        now = time.time()
        with self.connect() as conn:
            existing = conn.execute("SELECT created_at FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            created_at = existing["created_at"] if existing else now
            conn.execute(
                """
                INSERT OR REPLACE INTO jobs (
                    job_id, title, stage, needs_human_qc, payload_json, summary,
                    created_at, updated_at, job_type, work_dir, episode_dir,
                    review_mode, require_review_gate, retry_count, max_retries,
                    last_heartbeat_at, verdict_json
                )
                VALUES (?, ?, ?, 0, ?, '', ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, '')
                """,
                (
                    job_id,
                    title or job_id,
                    stage,
                    json.dumps(payload or {}, ensure_ascii=False),
                    created_at,
                    now,
                    job_type,
                    work_dir,
                    episode_dir,
                    review_mode,
                    int(bool(require_review_gate)),
                    max(0, min(5, int(max_retries))),
                    now,
                ),
            )
        return {
            "job_id": job_id,
            "title": title or job_id,
            "stage": stage,
            "job_type": job_type,
            "work_dir": work_dir,
            "episode_dir": episode_dir,
            "review_mode": review_mode,
            "require_review_gate": bool(require_review_gate),
        }

    def list_jobs(
        self,
        *,
        include_closed: bool = False,
        job_type: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 100))
        clauses: list[str] = []
        params: list[Any] = []
        if not include_closed:
            clauses.append("stage NOT IN ('DONE', 'CANCELLED')")
        if job_type:
            clauses.append("job_type = ?")
            params.append(job_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT job_id, title, stage, job_type, work_dir, episode_dir,
                   review_mode, require_review_gate, needs_human_qc,
                   retry_count, max_retries, summary, last_heartbeat_at, updated_at
            FROM jobs
            {where}
            ORDER BY updated_at ASC
            LIMIT ?
        """
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            job = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not job:
                return None
            runs = conn.execute(
                """
                SELECT run_id, step_name, status, error, created_at, updated_at
                FROM step_runs
                WHERE job_id = ?
                ORDER BY created_at DESC
                LIMIT 15
                """,
                (job_id,),
            ).fetchall()
            reviews = conn.execute(
                """
                SELECT review_id, review_type, reviewer, passed, gate_overridden, artifact_path, created_at
                FROM review_logs
                WHERE job_id = ?
                ORDER BY created_at DESC
                LIMIT 10
                """,
                (job_id,),
            ).fetchall()

        job_dict = dict(job)
        job_dict["payload"] = json.loads(job_dict.pop("payload_json") or "{}")
        verdict_raw = job_dict.pop("verdict_json", "")
        job_dict["latest_verdict"] = json.loads(verdict_raw) if verdict_raw else None
        job_dict["require_review_gate"] = bool(job_dict.get("require_review_gate", 0))
        job_dict["needs_human_qc"] = bool(job_dict.get("needs_human_qc", 0))
        job_dict["recent_runs"] = [dict(r) for r in runs]
        job_dict["recent_reviews"] = [
            {**dict(rv), "passed": bool(rv["passed"]), "gate_overridden": bool(rv["gate_overridden"])}
            for rv in reviews
        ]
        return job_dict

    def update_job_stage(
        self,
        *,
        job_id: str,
        next_stage: str,
        summary: str = "",
        needs_human_qc: bool = False,
        enforce_gate: bool = True,
        verdict: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if next_stage not in ALLOWED_STAGES:
            return {"error": f"非法阶段: {next_stage}", "allowed": sorted(ALLOWED_STAGES)}

        with self.connect() as conn:
            job = conn.execute(
                "SELECT stage, require_review_gate FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if not job:
                return {"error": f"任务不存在: {job_id}"}

            if enforce_gate and next_stage == "DONE" and bool(job["require_review_gate"]):
                passed_review = conn.execute(
                    """
                    SELECT review_id, created_at FROM review_logs
                    WHERE job_id = ? AND passed = 1
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (job_id,),
                ).fetchone()
                if not passed_review:
                    return {
                        "error": "REVIEW_GATE_REQUIRED: 该任务开启了审核硬门禁，必须先通过 submit_review_decision 校验后方可置为 DONE",
                        "job_id": job_id,
                        "current_stage": job["stage"],
                    }

            now = time.time()
            if verdict is not None:
                conn.execute(
                    """
                    UPDATE jobs
                    SET stage = ?, summary = ?, needs_human_qc = ?, verdict_json = ?, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        next_stage,
                        summary[:2000],
                        int(bool(needs_human_qc)),
                        json.dumps(verdict, ensure_ascii=False),
                        now,
                        job_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE jobs
                    SET stage = ?, summary = ?, needs_human_qc = ?, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (next_stage, summary[:2000], int(bool(needs_human_qc)), now, job_id),
                )
        return {
            "job_id": job_id,
            "stage": next_stage,
            "needs_human_qc": bool(needs_human_qc),
            "summary": summary[:2000],
        }

    def record_heartbeat(
        self,
        job_id: str,
        *,
        summary: str | None = None,
        stage: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self.connect() as conn:
            row = conn.execute("SELECT stage, summary FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not row:
                return {"error": f"任务不存在: {job_id}"}
            new_stage = stage if (stage and stage in ALLOWED_STAGES) else row["stage"]
            new_summary = summary[:2000] if summary is not None else row["summary"]
            conn.execute(
                """
                UPDATE jobs
                SET stage = ?, summary = ?, last_heartbeat_at = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (new_stage, new_summary, now, now, job_id),
            )
        return {"job_id": job_id, "stage": new_stage, "last_heartbeat_at": now}

    def increment_retry(self, job_id: str) -> tuple[int, int]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT retry_count, max_retries FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if not row:
                raise KeyError(f"任务不存在: {job_id}")
            new_count = int(row["retry_count"]) + 1
            conn.execute(
                "UPDATE jobs SET retry_count = ?, updated_at = ? WHERE job_id = ?",
                (new_count, time.time(), job_id),
            )
            return new_count, int(row["max_retries"])

    # ===== Step Runs =====
    def find_active_step_run(self, job_id: str, step_name: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT run_id, job_id, step_name, status, created_at, updated_at
                FROM step_runs
                WHERE job_id = ? AND step_name = ? AND status IN ('QUEUED', 'RUNNING')
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (job_id, step_name),
            ).fetchone()
        return dict(row) if row else None

    def create_step_run(self, job_id: str, step_name: str, request_obj: dict[str, Any]) -> str:
        run_id = f"run_{int(time.time())}_{secrets.token_hex(4)}"
        now = time.time()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO step_runs (run_id, job_id, step_name, status, request_json, created_at, updated_at)
                VALUES (?, ?, ?, 'QUEUED', ?, ?, ?)
                """,
                (run_id, job_id, step_name, json.dumps(request_obj or {}, ensure_ascii=False), now, now),
            )
            conn.execute(
                "UPDATE jobs SET stage = 'IN_PROGRESS', last_heartbeat_at = ?, updated_at = ? WHERE job_id = ?",
                (now, now, job_id),
            )
        return run_id

    def update_step_run(
        self,
        run_id: str,
        *,
        status: str,
        response_obj: dict[str, Any] | None = None,
        error: str = "",
    ) -> None:
        now = time.time()
        with self.connect() as conn:
            if response_obj is not None:
                conn.execute(
                    """
                    UPDATE step_runs
                    SET status = ?, response_json = ?, error = ?, updated_at = ?
                    WHERE run_id = ?
                    """,
                    (status, json.dumps(response_obj, ensure_ascii=False), error[:1500], now, run_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE step_runs
                    SET status = ?, error = ?, updated_at = ?
                    WHERE run_id = ?
                    """,
                    (status, error[:1500], now, run_id),
                )

    def get_step_run(self, run_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM step_runs WHERE run_id = ?", (run_id,)).fetchone()
        if not row:
            return None
        data = dict(row)
        data["request"] = json.loads(data.pop("request_json") or "{}")
        resp_raw = data.pop("response_json")
        data["response"] = json.loads(resp_raw) if resp_raw else None
        return data

    # ===== Review Logs =====
    def record_review(
        self,
        *,
        job_id: str,
        review_type: str,
        reviewer: str,
        passed: bool,
        gate_overridden: bool,
        verdict: dict[str, Any],
        artifact_path: str = "",
    ) -> str:
        review_id = f"rev_{int(time.time())}_{secrets.token_hex(4)}"
        now = time.time()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO review_logs (
                    review_id, job_id, review_type, reviewer, passed,
                    gate_overridden, verdict_json, artifact_path, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    review_id,
                    job_id,
                    review_type,
                    reviewer,
                    int(bool(passed)),
                    int(bool(gate_overridden)),
                    json.dumps(verdict, ensure_ascii=False),
                    artifact_path,
                    now,
                ),
            )
        return review_id
