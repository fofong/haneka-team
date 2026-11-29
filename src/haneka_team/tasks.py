"""Task / Run lifecycle + five budgets (§5.2) + four semantics (§5.4)."""
from __future__ import annotations

import secrets
import uuid
from hashlib import sha256
from threading import RLock

from .events import EventStore


class BudgetExceeded(Exception):
    pass


class InvalidTaskTransition(ValueError):
    pass


class InvalidRunClaim(ValueError):
    pass


class TaskService:
    def __init__(self, store: EventStore, enforce_budgets: bool = True):
        self.store = store
        self.enforce = enforce_budgets
        self._tasks: dict[str, dict] = {}
        self._runs: dict[str, dict] = {}
        self._budgets: dict[tuple[str, str], dict] = {}
        self._usage: dict[tuple[str, str], dict] = {}
        self._forced: set[tuple[str, str]] = set()
        self._cursor = 0
        self._transitions = RLock()
        self._project_new()

    # ---- message (lightweight record for task origin) ----
    def record_message(self, group_id: str, sender: str, text: str) -> dict:
        msg = {"group_id": group_id, "message_id": uuid.uuid4().hex, "sender": sender, "text": text}
        self.store.append("message.created", msg, idempotency_key=f"msg-{msg['message_id']}")
        self._project_new()
        return msg

    # ---- Task ----
    def group_tasks(self, group_id: str) -> list[dict]:
        with self._transitions:
            return [dict(t) for t in self._tasks.values() if t["group_id"] == group_id]

    def create_task(self, group_id: str, origin_message_id: str | None, assignee: str, title: str,
                    *, brief: str | None = None, idempotency_key: str | None = None) -> dict:
        task_id = (uuid.uuid5(uuid.NAMESPACE_URL, idempotency_key).hex
                   if idempotency_key else uuid.uuid4().hex)
        task = {
            "group_id": group_id,
            "task_id": task_id,
            "origin_message_id": origin_message_id,
            "assignee": assignee,
            "title": title,
            "status": "queued",
        }
        if brief is not None:
            task["brief"] = brief
        if idempotency_key:
            event = self.store.append_idempotent("task.created", task, idempotency_key)
        else:
            event = self.store.append("task.created", task, idempotency_key=f"task-{task['task_id']}-created")
        self._project_new()
        return dict(self._tasks[event["payload"]["task_id"]])

    def start_run(self, task_id: str, agent_id: str) -> dict:
        return self._start_run(task_id, agent_id)

    def claim_run(self, task_id: str, agent_id: str) -> dict:
        token = secrets.token_hex(32)
        run = self._start_run(task_id, agent_id, claim_digest=self._claim_digest(token))
        return {"task_id": task_id, "run_id": run["run_id"], "agent_id": agent_id, "claim_token": token,
                "brief": self.get_task(task_id)["brief"]}

    @staticmethod
    def _claim_digest(token: str) -> str:
        return sha256(token.encode("utf-8")).hexdigest()

    def _start_run(self, task_id: str, agent_id: str, *, claim_digest: str | None = None) -> dict:
        with self._transitions:
            task = self._tasks[task_id]
            if task["status"] != "queued" or agent_id != task["assignee"]:
                raise InvalidTaskTransition("只有任务指定的执行者可以启动待执行任务")
            if bool(task.get("brief")) != (claim_digest is not None):
                raise InvalidTaskTransition("有执行说明的任务必须由本机 Worker 认领；旧任务缺少执行说明")
            run = {"task_id": task_id, "group_id": task["group_id"], "run_id": uuid.uuid4().hex,
                   "agent_id": agent_id, "status": "running"}
            payload = {**run, "claim_digest": claim_digest} if claim_digest else run
            event = self.store.append("run.started", payload, idempotency_key=f"task-{task_id}-run-started")
            self._project_new()
            if event["payload"]["run_id"] != run["run_id"]:
                raise InvalidTaskTransition("任务已被认领")
            return run

    def complete_run(self, run_id: str, result: str) -> dict:
        with self._transitions:
            run = self._runs[run_id]
            if run.get("claim_digest"):
                raise InvalidTaskTransition("本机 Worker 执行必须使用已绑定的回执凭证")
            return self._finish_run(run, "completed", result)

    def finish_claimed_run(self, run_id: str, token: str, outcome: str, result: str | None) -> dict:
        with self._transitions:
            run = self._runs[run_id]
            digest = run.get("claim_digest")
            if not digest or not secrets.compare_digest(digest, self._claim_digest(token)):
                raise InvalidRunClaim("此凭证不对应当前执行")
            if (outcome == "completed" and (result is None or not result.strip())) or (
                outcome == "failed" and result is not None
            ) or outcome not in ("completed", "failed"):
                raise InvalidTaskTransition("成功须提交非空文本，失败不得附带成果")
            self._finish_run(run, outcome, result)
            return self.get_task(run["task_id"])

    def _finish_run(self, run: dict, outcome: str, result: str | None) -> dict:
        run_id = run["run_id"]
        task = self._tasks[run["task_id"]]
        if run["status"] != "running":
            if task.get("run_id") == run_id and outcome == run["status"] and result == run.get("result"):
                return self._public_run(run)
            raise InvalidTaskTransition("同一执行回执不能改写")
        if (task.get("run_id") != run_id or task["status"] != "running"
                or (outcome == "completed" and (result is None or not result.strip()))):
            raise InvalidTaskTransition("必须提交当前执行的非空交付回执")
        done = {**self._public_run(run), "group_id": task["group_id"], "status": outcome}
        if result is not None:
            done["result"] = result
        event = self.store.append(f"run.{outcome}", done, idempotency_key=f"run-{run_id}-final")
        self._project_new()
        if event["kind"] != f"run.{outcome}" or event["payload"].get("result") != result:
            raise InvalidTaskTransition("同一执行回执不能改写")
        return self._public_run(self._runs[run_id])

    @staticmethod
    def _public_run(run: dict) -> dict:
        return {k: v for k, v in run.items() if k != "claim_digest"}

    def accept_task(self, task_id: str, accepted_by: str, run_id: str | None, delivery_sha256: str | None) -> dict:
        with self._transitions:
            task = self._tasks[task_id]
            accepted_by = accepted_by.strip()
            delivery = self._delivery(task)
            if not delivery:
                raise InvalidTaskTransition("仅有有效交付回执的任务可验收")
            if not accepted_by or accepted_by == task["assignee"].strip():
                raise InvalidTaskTransition("执行者不能验收自己的交付")
            if run_id != delivery["run_id"] or delivery_sha256 != delivery["sha256"]:
                raise InvalidTaskTransition("请打开任务详情，核对当前交付版本后验收")
            if (task["status"] == "completed" and task.get("accepted_by") == accepted_by
                    and task.get("delivery_sha256") == delivery_sha256):
                return dict(task)
            if task["status"] != "awaiting_acceptance":
                raise InvalidTaskTransition("此任务不处于待验收状态")
            acc = {"task_id": task_id, "group_id": task["group_id"], "run_id": run_id,
                   "accepted_by": accepted_by, "delivery_sha256": delivery_sha256}
            self.store.append("task.accepted", acc, idempotency_key=f"task-{task_id}-accepted")
            self._project_new()
            return dict(self._tasks[task_id])

    def _delivery(self, task: dict) -> dict | None:
        run = self._runs.get(task.get("run_id", ""))
        if run is None or run["status"] != "completed":
            return None
        text = run.get("result")
        if not isinstance(text, str) or not text.strip():
            return None
        return {"run_id": run["run_id"], "text": text, "sha256": sha256(text.encode("utf-8")).hexdigest()}

    def get_task(self, task_id: str) -> dict:
        with self._transitions:
            task = self._tasks[task_id]
            return {**task, "delivery": self._delivery(task)}

    def get_run(self, run_id: str) -> dict:
        with self._transitions:
            return self._public_run(self._runs[run_id])

    # ---- budgets (§5.2: utterances 与 executions 分离) ----
    def set_budget(self, group_id: str, agent_id: str, utterances: int | None = None, executions: int | None = None) -> None:
        b = {"group_id": group_id, "agent_id": agent_id, "utterances": utterances, "executions": executions}
        self.store.append("budget.set", b, idempotency_key=f"budget-{group_id}-{agent_id}")
        self._project_new()

    def record_utterance(self, group_id: str, agent_id: str) -> None:
        self._charge(group_id, agent_id, "utterances")

    def record_execution(self, group_id: str, agent_id: str) -> None:
        self._charge(group_id, agent_id, "executions")

    def budget_usage(self, group_id: str, agent_id: str) -> dict:
        return dict(self._usage.get((group_id, agent_id), {"utterances": 0, "executions": 0}))

    def best_effort_summary(self, group_id: str, agent_id: str) -> dict:
        usage = self.budget_usage(group_id, agent_id)
        return {
            "forced_stop": (group_id, agent_id) in self._forced,
            "已发言": usage["utterances"],
            "已执行": usage["executions"],
            "未竟事项": ["预算耗尽，任务未验收，需人工复核后续排期"],
        }

    def _charge(self, group_id: str, agent_id: str, dim: str) -> None:
        key = (group_id, agent_id)
        usage = self._usage.setdefault(key, {"utterances": 0, "executions": 0})
        limit = self._budgets.get(key, {}).get(dim)
        if self.enforce and limit is not None and usage[dim] >= limit:
            self.store.append(
                "budget.exceeded",
                {"group_id": group_id, "agent_id": agent_id, "dimension": dim, "limit": limit},
                idempotency_key=f"budget-exceeded-{group_id}-{agent_id}-{dim}-{usage[dim]}",
            )
            self._project_new()
            raise BudgetExceeded(f"{agent_id} {dim} budget exceeded ({limit})")
        self.store.append(
            f"{dim}.counted", {"group_id": group_id, "agent_id": agent_id},
            idempotency_key=f"{dim}-{group_id}-{agent_id}-{usage[dim]}",
        )
        self._project_new()

    # ---- projection ----
    def _project_new(self) -> None:
        with self._transitions:
            events = self.store.since(self._cursor)
            for e in events:
                self._project(e)
                self._cursor = e["seq"]

    def _project(self, e: dict) -> None:
        p = e["payload"]
        k = e["kind"]
        # Older versions could append a transition before checking its parent ID.
        # Keep those rows for audit, but never project an orphan into a live task.
        task = self._tasks.get(p.get("task_id"))
        if k == "task.created":
            self._tasks[p["task_id"]] = dict(p)
        elif k == "run.started" and task is not None:
            self._runs[p["run_id"]] = dict(p)
            task.update(status="running", run_id=p["run_id"])
        elif k == "run.completed" and task is not None and p["run_id"] in self._runs:
            self._runs[p["run_id"]].update(status="completed", result=p.get("result"))
            if task.get("run_id") == p["run_id"]:
                task["status"] = "awaiting_acceptance"
        elif k == "run.failed" and task is not None and p["run_id"] in self._runs:
            self._runs[p["run_id"]]["status"] = "failed"
            if task.get("run_id") == p["run_id"]:
                task["status"] = "failed"
        elif k == "task.accepted" and task is not None:
            task.update(status="completed", accepted_by=p.get("accepted_by"),
                        delivery_sha256=p.get("delivery_sha256"))
        elif k == "budget.set":
            self._budgets[(p["group_id"], p["agent_id"])] = p
        elif k in ("utterances.counted", "executions.counted"):
            dim = "utterances" if k == "utterances.counted" else "executions"
            u = self._usage.setdefault((p["group_id"], p["agent_id"]), {"utterances": 0, "executions": 0})
            u[dim] += 1
        elif k == "budget.exceeded":
            self._forced.add((p["group_id"], p["agent_id"]))
