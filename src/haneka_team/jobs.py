"""P0 持久任务队列（v1 D6 / v2 §P0）：SQLite jobs 表，原子 claim + 租约 + 重试上限 + 死信。

设计约束：
- BEGIN IMMEDIATE + busy_timeout=5000 + wal_autocheckpoint=1000（v1 §E、D6）。
- R6 语义：每次认领递增 fencing_token；完成/失败回执必须携带当前 fencing_token，
  过期租约的旧持有者回执一律拒绝；complete 对同 token 幂等（回执重放返回原结果，不报错）。
- 幂等入队：UNIQUE(idempotency_key)，冲突回读原回执（不是报错）。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid

TERMINAL = ("done", "dead")


class JobError(Exception):
    """状态机违例（越权回执、过期 fencing、非法状态迁移）。"""


class JobQueue:
    def __init__(self, path: str, busy_timeout: int = 5000):
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._lock = threading.RLock()
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(f"PRAGMA busy_timeout={busy_timeout}")
        self._db.execute("PRAGMA wal_autocheckpoint=1000")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS jobs (
                 job_id TEXT PRIMARY KEY,
                 kind TEXT NOT NULL,
                 payload TEXT NOT NULL,
                 status TEXT NOT NULL CHECK (status IN ('pending','running','done','dead')),
                 idempotency_key TEXT UNIQUE,
                 attempts INTEGER NOT NULL DEFAULT 0,
                 max_attempts INTEGER NOT NULL DEFAULT 3,
                 lease_owner TEXT,
                 lease_expires_at REAL,
                 fencing_token INTEGER NOT NULL DEFAULT 0,
                 result TEXT,
                 last_error TEXT,
                 created_ts REAL NOT NULL DEFAULT (strftime('%s','now')),
                 updated_ts REAL
               )"""
        )
        self._db.execute("CREATE INDEX IF NOT EXISTS idx_jobs_claim ON jobs(status, created_ts)")

    # ---------- 入队 ----------

    def enqueue(self, kind: str, payload: dict, idempotency_key: str | None = None,
                max_attempts: int = 3) -> dict:
        job_id = uuid.uuid4().hex
        with self._lock:
            try:
                self._db.execute(
                    "INSERT INTO jobs (job_id, kind, payload, status, idempotency_key, max_attempts) "
                    "VALUES (?,?,?,'pending',?,?)",
                    (job_id, kind, json.dumps(payload, ensure_ascii=False), idempotency_key, max_attempts),
                )
            except sqlite3.IntegrityError:
                # 幂等键冲突：回读原回执（幂等成功，不报错）
                pass
            return self.get_by_key(idempotency_key) if idempotency_key else self.get(job_id)

    # ---------- 认领 ----------

    def claim(self, worker: str, lease_seconds: float = 60.0,
              kind: str | None = None) -> dict | None:
        now = time.time()
        kind_filter = " AND kind=?" if kind is not None else ""
        kind_params = (kind,) if kind is not None else ()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                # 租约过期回收：仍有重试余量回 pending，否则入死信
                self._db.execute(
                    "UPDATE jobs SET status = CASE WHEN attempts >= max_attempts THEN 'dead' ELSE 'pending' END, "
                    "lease_owner=NULL, lease_expires_at=NULL, updated_ts=? "
                    "WHERE status='running' AND lease_expires_at <= ?" + kind_filter,
                    (now, now, *kind_params),
                )
                row = self._db.execute(
                    "SELECT job_id, fencing_token FROM jobs WHERE status='pending' "
                    + kind_filter + " ORDER BY created_ts, job_id LIMIT 1",
                    kind_params,
                ).fetchone()
                if row is None:
                    self._db.execute("COMMIT")
                    return None
                job_id, token = row
                self._db.execute(
                    "UPDATE jobs SET status='running', lease_owner=?, lease_expires_at=?, "
                    "fencing_token=?, attempts=attempts+1, updated_ts=? WHERE job_id=?",
                    (worker, now + lease_seconds, token + 1, now, job_id),
                )
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return self.get(job_id)

    def heartbeat(self, job_id: str, worker: str, fencing_token: int,
                  lease_seconds: float = 60.0) -> bool:
        now = time.time()
        with self._lock:
            cur = self._db.execute(
                "UPDATE jobs SET lease_expires_at=?, updated_ts=? "
                "WHERE job_id=? AND status='running' AND lease_owner=? AND fencing_token=?",
                (now + lease_seconds, now, job_id, worker, fencing_token),
            )
        if cur.rowcount != 1:
            raise JobError(f"heartbeat rejected: not current lease holder for {job_id}")
        return True

    # ---------- 回执 ----------

    def complete(self, job_id: str, worker: str, fencing_token: int, result: dict | None = None) -> dict:
        with self._lock:
            job = self._require_current_lease(job_id, worker, fencing_token, allow_done=True)
            if job["status"] == "done":
                return job  # 同 token 重放：返回原回执（R6 幂等）
            self._db.execute(
                "UPDATE jobs SET status='done', result=?, lease_owner=NULL, lease_expires_at=NULL, updated_ts=? "
                "WHERE job_id=?",
                (json.dumps(result, ensure_ascii=False) if result is not None else None, time.time(), job_id),
            )
            return self.get(job_id)

    def fail(self, job_id: str, worker: str, fencing_token: int, error: str) -> dict:
        with self._lock:
            self._require_current_lease(job_id, worker, fencing_token)
            job = self.get(job_id)
            status = "dead" if job["attempts"] >= job["max_attempts"] else "pending"
            self._db.execute(
                "UPDATE jobs SET status=?, last_error=?, lease_owner=NULL, lease_expires_at=NULL, updated_ts=? "
                "WHERE job_id=?",
                (status, error, time.time(), job_id),
            )
            return self.get(job_id)

    def requeue(self, job_id: str) -> dict:
        with self._lock:
            job = self.get(job_id)
            if job["status"] != "dead":
                raise JobError(f"requeue only allowed from dead, got {job['status']}")
            self._db.execute(
                "UPDATE jobs SET status='pending', attempts=0, last_error=NULL, "
                "lease_owner=NULL, lease_expires_at=NULL, updated_ts=? WHERE job_id=?",
                (time.time(), job_id),
            )
            return self.get(job_id)

    # ---------- 读取 ----------

    def get(self, job_id: str) -> dict:
        with self._lock:
            row = self._db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise JobError(f"job not found: {job_id}")
            return self._row_to_job(row)

    def get_by_key(self, idempotency_key: str) -> dict:
        with self._lock:
            row = self._db.execute("SELECT * FROM jobs WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            if row is None:
                raise JobError(f"job not found for key: {idempotency_key}")
            return self._row_to_job(row)

    def dead_letters(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM jobs WHERE status='dead' ORDER BY updated_ts"
            ).fetchall()
            return [self._row_to_job(r) for r in rows]

    def stats(self) -> dict:
        with self._lock:
            rows = self._db.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall()
            counts = dict(rows)
            return {s: counts.get(s, 0) for s in ("pending", "running", "done", "dead")}

    # ---------- 内部 ----------

    def _require_current_lease(self, job_id: str, worker: str, fencing_token: int,
                               allow_done: bool = False) -> dict:
        job = self.get(job_id)
        if job["status"] == "done" and allow_done:
            if job["fencing_token"] != fencing_token:
                raise JobError(f"stale fencing token for completed job {job_id}")
            return job
        if job["status"] != "running":
            raise JobError(f"job {job_id} not running (status={job['status']})")
        if job["lease_owner"] != worker or job["fencing_token"] != fencing_token:
            raise JobError(f"stale or foreign lease holder for job {job_id}")
        return job

    _KEYS = ("job_id", "kind", "payload", "status", "idempotency_key", "attempts",
             "max_attempts", "lease_owner", "lease_expires_at", "fencing_token",
             "result", "last_error", "created_ts", "updated_ts")

    @classmethod
    def _row_to_job(cls, row) -> dict:
        job = dict(zip(cls._KEYS, row))
        job["payload"] = json.loads(job["payload"])
        job["result"] = json.loads(job["result"]) if job["result"] else None
        return job
