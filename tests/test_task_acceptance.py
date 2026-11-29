from hashlib import sha256

import pytest
from fastapi.testclient import TestClient

from haneka_team.events import EventStore
from haneka_team.server import create_app


def test_task_acceptance_waits_for_current_delivery_and_rejects_self_review(tmp_path):
    db = str(tmp_path / "team.db")
    digest = sha256(b"delivery draft").hexdigest()
    with TestClient(create_app(db)) as team:
        gid = team.post("/groups", json={"name": "验收"}).json()["group_id"]
        task = team.post("/tasks", json={"group_id": gid, "assignee": "writer", "title": "draft"}).json()
        endpoint = f"/tasks/{task['task_id']}"
        assert team.post(endpoint + "/accept", json={"accepted_by": "reviewer"}).status_code == 409
        run = team.post(endpoint + "/runs", json={"agent_id": "writer"}).json()["run_id"]
        assert team.post(endpoint + "/accept", json={"accepted_by": "reviewer"}).status_code == 409
        result = f"/runs/{run}/complete"
        review = {"accepted_by": "reviewer", "run_id": run, "delivery_sha256": digest}
        assert team.post(result, json={"result": " "}).status_code == 409
        assert team.post(result, json={"result": "delivery draft"}).status_code == 200
        assert team.post(result, json={"result": "other text"}).status_code == 409
        assert team.post(endpoint + "/accept", json={**review, "accepted_by": "writer"}).status_code == 409
        for bad in ({"run_id": "stale"}, {"delivery_sha256": "0" * 64}):
            assert team.post(endpoint + "/accept", json={**review, **bad}).status_code == 409
        assert team.post(endpoint + "/accept", json={"accepted_by": "reviewer"}).status_code == 409
        detail = team.get(endpoint).json()
        assert detail["status"] == "awaiting_acceptance"
        assert detail["delivery"] == {"run_id": run, "text": "delivery draft", "sha256": digest}
        assert team.post(endpoint + "/accept", json=review).json()["status"] == "completed"
        again = team.post(endpoint + "/accept", json=review)
        assert again.status_code == 200
        assert team.post(endpoint + "/runs", json={"agent_id": "writer"}).status_code == 409
        accepted = [e for e in team.get(f"/groups/{gid}/events").json() if e["kind"] == "task.accepted"]
        assert len(accepted) == 1 and accepted[0]["payload"]["run_id"] == run
        assert accepted[0]["payload"]["delivery_sha256"] == digest
        assert team.get(endpoint).json()["accepted_by"] == "reviewer"
        other_gid = team.post("/groups", json={"name": "隔离"}).json()["group_id"]
        assert team.get(f"/groups/{other_gid}/tasks").json() == []
        assert team.get(f"/groups/{other_gid}/events").json()[-1]["kind"] == "group.created"

    with TestClient(create_app(db)) as restarted:
        detail = restarted.get(endpoint).json()
        assert detail["status"] == "completed"
        assert detail["delivery"]["sha256"] == detail["delivery_sha256"] == digest
        assert restarted.post(endpoint + "/accept", json=review).status_code == 200


def test_legacy_orphan_records_do_not_prevent_projection(tmp_path):
    db = str(tmp_path / "legacy.db")
    store = EventStore(db)
    store.append("run.started", {"task_id": "old-missing", "run_id": "orphan"})
    store.append("task.accepted", {"task_id": "old-missing", "accepted_by": "old-reviewer"})
    app = create_app(db)
    with TestClient(app) as team:
        assert team.get("/tasks/old-missing").status_code == 404
        assert app.state.store.count() == 2  # Keep raw history intact.


@pytest.mark.parametrize("endpoint,payload", [
    ("/tasks/missing/accept", {"accepted_by": "reviewer"}),
    ("/tasks/missing/runs", {"agent_id": "worker"}),
    ("/runs/missing/complete", {"result": "draft"}),
])
def test_unknown_task_or_run_does_not_emit_orphan_events(tmp_path, endpoint, payload):
    app = create_app(str(tmp_path / "team.db"))
    with TestClient(app) as team:
        assert team.post(endpoint, json=payload).status_code == 404
        assert app.state.store.since(0) == []
