"""Isolated Team task → Haneka Agent Worker → versioned delivery contract."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

import httpx
import pytest
from fastapi.testclient import TestClient

from haneka_team import cli
from haneka_team.host_agent import HostAgentError
from haneka_team.server import create_app

BASE = "/local/task-execution"


def local(db):
    return TestClient(create_app(str(db), local_only=True, local_task_execution=True), base_url="http://127.0.0.1")


def setup_task(team, *, agent=True, brief: str | None = "只处理这个执行说明"):
    gid = team.post("/groups", json={"name": "执行验收", "mode": "default_silent"}).json()["group_id"]
    other = team.post("/groups", json={"name": "另一群"}).json()["group_id"]
    team.post(f"/groups/{other}/members", json={"kind": "agent", "name": "writer"}).raise_for_status()
    member = team.post(f"/groups/{gid}/members", json={"kind": "agent", "name": "writer"}).raise_for_status().json()
    team.post(f"/groups/{gid}/messages", json={"sender": "human", "text": "不是执行输入"}).raise_for_status()
    task = team.post("/tasks", json={"group_id": gid, "assignee": "writer", "title": "标题，不是提示", "brief": brief})
    task.raise_for_status()
    if not agent:
        team.delete(f"/groups/{gid}/members/{member['member_id']}").raise_for_status()
    return gid, task.json()["task_id"]


def claim(team, tid, agent="writer", **kwargs):
    return team.post(f"{BASE}/tasks/{tid}/claim", json={"agent_id": agent}, **kwargs)


def finish(team, task_run, **body):
    return team.post(f"{BASE}/runs/{task_run['run_id']}/finish", json=body)


def test_group_task_worker_persists_result_for_review_not_acceptance(tmp_path):
    db = tmp_path / "team.db"
    with local(db) as team:
        gid, tid = setup_task(team)
        before = team.get("/credits/writer").json()

        def runner(brief):
            assert brief == "只处理这个执行说明"
            assert team.get(f"/tasks/{tid}").json()["status"] == "running"
            return "待审核的实际文本"

        assert cli.run_group_task(team, "", "writer", tid, runner) == "awaiting_acceptance"
        delivery = team.get(f"/tasks/{tid}").json()["delivery"]
        assert delivery["text"] == "待审核的实际文本"
        assert delivery["sha256"] == sha256(delivery["text"].encode()).hexdigest()
        assert team.get("/credits/writer").json() == before
        assert team.get("/a2a/tasks").json() == []
        assert team.get(f"/groups/{gid}/messages").json()[0]["text"] == "不是执行输入"
        assert claim(team, tid).status_code == 409
    with local(db) as team:
        task = team.get(f"/tasks/{tid}").json()
        assert task["status"] == "awaiting_acceptance" and task["delivery"] == delivery
        saved = team.post(f"/tasks/{tid}/accept", json={"accepted_by": "reviewer", "run_id": delivery["run_id"],
                                                      "delivery_sha256": delivery["sha256"]})
        assert saved.status_code == 200 and saved.json()["status"] == "completed"


def test_counterexample_unmatched_group_or_role_cannot_claim(tmp_path):
    with local(tmp_path / "team.db") as team:
        gid, tid = setup_task(team, agent=False)
        assert claim(team, tid).status_code == 403  # Same name exists in another group only.
        team.post(f"/groups/{gid}/members", json={"kind": "agent", "name": "other"}).raise_for_status()
        assert claim(team, tid, "other").status_code == 403
        assert team.get(f"/tasks/{tid}").json()["status"] == "queued"


def test_counterexample_claim_is_opt_in_and_rejects_no_brief_or_browser_origin(tmp_path):
    with TestClient(create_app(str(tmp_path / "default.db"), local_only=True), base_url="http://127.0.0.1") as app:
        assert claim(app, "a" * 32).status_code == 404
    with pytest.raises(ValueError, match="loopback"):
        create_app(str(tmp_path / "bad.db"), local_task_execution=True)
    with local(tmp_path / "team.db") as team:
        _, empty = setup_task(team, brief=None)
        assert claim(team, empty).status_code == 409
        _, tid = setup_task(team)
        assert claim(team, tid, headers={"Origin": "https://other.invalid"}).status_code == 403
        assert team.get(f"/tasks/{tid}").json()["status"] == "queued"


def test_counterexample_only_one_claim_and_no_legacy_result_injection(tmp_path):
    db = tmp_path / "team.db"
    with local(db) as team:
        gid, tid = setup_task(team)
        assert team.post(f"/tasks/{tid}/runs", json={"agent_id": "writer"}).status_code == 409
        with ThreadPoolExecutor(max_workers=8) as pool:
            claims = list(pool.map(lambda _: claim(team, tid), range(8)))
        winners = [r.json() for r in claims if r.status_code == 200]
        assert len(winners) == 1 and sum(r.status_code == 409 for r in claims) == 7
        run = winners[0]
        token = run["claim_token"]
        feed = team.get(f"/groups/{gid}/events").json()
        assert all(token not in str(event) and "claim_digest" not in event["payload"] for event in feed)
        start = next(e for e in feed if e["kind"] == "run.started")
        with team.websocket_connect(f"ws://127.0.0.1/ws/{gid}?last_seq={start['seq'] - 1}") as live:
            assert live.receive_json() == start
        assert team.post(f"/runs/{run['run_id']}/complete", json={"result": "fake"}).status_code == 409
    with local(db) as team:
        assert claim(team, tid).status_code == 409
        assert finish(team, run, claim_token="0" * 64, outcome="completed", result="fake").status_code == 403
        body = {"claim_token": token, "outcome": "completed", "result": "bound version"}
        assert finish(team, run, **body).json()["status"] == "awaiting_acceptance"
        assert finish(team, run, **body).status_code == 200
        assert finish(team, run, **(body | {"result": "replacement"})).status_code == 409
        events = team.get(f"/groups/{gid}/events").json()
        assert sum(event["kind"] == "run.completed" for event in events) == 1
        assert all(token not in str(event) and "claim_digest" not in event["payload"] for event in events)


@pytest.mark.parametrize("failure", ["exception", "blank"])
def test_counterexample_runtime_failure_has_no_result_or_retry(tmp_path, failure):
    db = tmp_path / "team.db"
    with local(db) as team:
        gid, tid = setup_task(team)
        calls = []

        def run(brief):
            calls.append(brief)
            if failure == "exception":
                raise HostAgentError("internal path not for the group")
            return "  "

        assert cli.run_group_task(team, "", "writer", tid, run) == "failed"
        assert len(calls) == 1
        task = team.get(f"/tasks/{tid}").json()
        assert task["status"] == "failed" and task["delivery"] is None
        assert team.post(f"/tasks/{tid}/accept", json={"accepted_by": "reviewer"}).status_code == 409
        assert "internal path" not in team.get(f"/groups/{gid}/events").text
    with local(db) as team:
        with pytest.raises(httpx.HTTPStatusError):
            cli.run_group_task(team, "", "writer", tid, lambda _: pytest.fail("must not re-execute"))
        assert team.get(f"/tasks/{tid}").json()["status"] == "failed"


def test_counterexample_lost_finish_response_does_not_rerun_model(tmp_path):
    with local(tmp_path / "team.db") as team:
        _, tid = setup_task(team)
        calls = []

        class LostResponse:
            def post(self, url, *, json):
                response = team.post(url, json=json)
                if url.endswith("/finish"):
                    response.raise_for_status()  # Commit is known to the test only.
                    raise httpx.ReadTimeout("receipt lost")
                return response

        def run(brief):
            calls.append(brief)
            return "already saved"

        with pytest.raises(httpx.ReadTimeout):
            cli.run_group_task(LostResponse(), "", "writer", tid, run)
        assert team.get(f"/tasks/{tid}").json()["delivery"]["text"] == "already saved"
        with pytest.raises(httpx.HTTPStatusError) as duplicate:
            cli.run_group_task(LostResponse(), "", "writer", tid, run)
        assert duplicate.value.response.status_code == 409
        assert len(calls) == 1


def test_review_before_worker_reads_finish_receipt_is_still_success(tmp_path):
    with local(tmp_path / "team.db") as team:
        _, tid = setup_task(team)

        class FastReviewer:
            def post(self, url, *, json):
                response = team.post(url, json=json)
                if url.endswith("/finish"):
                    response.raise_for_status()
                    delivery = team.get(f"/tasks/{tid}").json()["delivery"]
                    team.post(f"/tasks/{tid}/accept", json={"accepted_by": "reviewer", "run_id": delivery["run_id"],
                                                         "delivery_sha256": delivery["sha256"]}).raise_for_status()
                    return team.post(url, json=json)
                return response

        assert cli.run_group_task(FastReviewer(), "", "writer", tid, lambda _: "approved") == "completed"
