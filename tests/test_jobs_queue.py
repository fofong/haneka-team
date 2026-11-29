"""P0 持久任务队列（D6）：原子 claim / 租约 / 重试上限 / 死信 + R6 fencing 语义反例对。"""
import threading
import time

import pytest

from haneka_team.jobs import JobError, JobQueue


@pytest.fixture()
def queue(tmp_path):
    return JobQueue(str(tmp_path / "jobs.db"))


def test_enqueue_idempotent_returns_original(queue):
    a = queue.enqueue("deliver", {"n": 1}, idempotency_key="k1")
    b = queue.enqueue("deliver", {"n": 2}, idempotency_key="k1")
    assert a["job_id"] == b["job_id"]
    assert queue.stats()["pending"] == 1


def test_claim_single_winner_under_race(tmp_path):
    q = JobQueue(str(tmp_path / "race.db"))
    q.enqueue("one", {})
    winners = []
    barrier = threading.Barrier(8)

    def worker(i):
        barrier.wait()
        job = q.claim(f"w{i}", lease_seconds=30)
        if job:
            winners.append(job["job_id"])

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(winners) == 1  # 反例：双认领


def test_claim_empty_returns_none(queue):
    assert queue.claim("w", lease_seconds=5) is None


def test_claim_filters_job_kind(queue):
    queue.enqueue("chat.group_reply", {"message_id": "m1"})
    queue.enqueue("task.collaborative", {"task_id": "t1"})

    task = queue.claim("task-worker", kind="task.collaborative")
    reply = queue.claim("reply-worker", kind="chat.group_reply")

    assert task["kind"] == "task.collaborative"
    assert reply["kind"] == "chat.group_reply"


def test_lease_expiry_allows_reclaim_with_fencing_bump(queue):
    job = queue.enqueue("slow", {})
    first = queue.claim("w1", lease_seconds=0.05)
    assert first["fencing_token"] == 1
    time.sleep(0.1)
    second = queue.claim("w2", lease_seconds=30)
    assert second["job_id"] == job["job_id"]
    assert second["fencing_token"] == 2  # 新 Worker 重认领必须升 fencing


def test_stale_fencing_token_rejected(queue):
    job = queue.enqueue("slow", {})
    a = queue.claim("w1", lease_seconds=0.05)
    time.sleep(0.1)
    queue.claim("w2", lease_seconds=30)
    with pytest.raises(JobError):  # 反例：旧持有者凭过期租约回执落库
        queue.complete(job["job_id"], worker="w1", fencing_token=a["fencing_token"], result={"late": True})


def test_complete_idempotent_same_token(queue):
    queue.enqueue("x", {}, idempotency_key="x1")
    job = queue.claim("w1", lease_seconds=30)
    r1 = queue.complete(job["job_id"], worker="w1", fencing_token=job["fencing_token"], result={"ok": 1})
    r2 = queue.complete(job["job_id"], worker="w1", fencing_token=job["fencing_token"], result={"ok": 1})
    assert r1["status"] == "done" and r2["status"] == "done"  # 回执重放幂等，不报错


def test_non_owner_cannot_complete(queue):
    queue.enqueue("x", {})
    job = queue.claim("w1", lease_seconds=30)
    with pytest.raises(JobError):  # 反例：他人冒领完成
        queue.complete(job["job_id"], worker="w2", fencing_token=job["fencing_token"])


def test_retry_limit_routes_to_dead_letter(queue):
    queue.enqueue("flaky", {}, max_attempts=2)
    j1 = queue.claim("w", lease_seconds=30)
    queue.fail(j1["job_id"], worker="w", fencing_token=j1["fencing_token"], error="boom1")
    assert queue.get(j1["job_id"])["status"] == "pending"  # 未达上限回队重试
    j2 = queue.claim("w", lease_seconds=30)
    queue.fail(j2["job_id"], worker="w", fencing_token=j2["fencing_token"], error="boom2")
    dead = queue.get(j1["job_id"])
    assert dead["status"] == "dead"
    assert queue.claim("w", lease_seconds=30) is None  # 死信不可再认领
    assert [d["job_id"] for d in queue.dead_letters()] == [j1["job_id"]]


def test_dead_letter_manual_requeue(queue):
    queue.enqueue("flaky", {}, max_attempts=1)
    j = queue.claim("w", lease_seconds=30)
    queue.fail(j["job_id"], worker="w", fencing_token=j["fencing_token"], error="boom")
    assert queue.get(j["job_id"])["status"] == "dead"
    queue.requeue(j["job_id"])
    assert queue.get(j["job_id"])["status"] == "pending"
    again = queue.claim("w", lease_seconds=30)
    assert again["job_id"] == j["job_id"]


def test_heartbeat_extends_only_for_owner(queue):
    queue.enqueue("hb", {})
    job = queue.claim("w1", lease_seconds=0.2)
    assert queue.heartbeat(job["job_id"], worker="w1", fencing_token=job["fencing_token"], lease_seconds=5)
    with pytest.raises(JobError):  # 反例：他人续租
        queue.heartbeat(job["job_id"], worker="w2", fencing_token=job["fencing_token"], lease_seconds=5)


def test_wal_and_busy_timeout_configured(tmp_path):
    q = JobQueue(str(tmp_path / "cfg.db"))
    mode = q._db.execute("PRAGMA journal_mode").fetchone()[0]
    bt = q._db.execute("PRAGMA busy_timeout").fetchone()[0]
    ac = q._db.execute("PRAGMA wal_autocheckpoint").fetchone()[0]
    assert mode == "wal"
    assert bt >= 5000
    assert ac == 1000
