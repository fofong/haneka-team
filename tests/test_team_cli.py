"""The Team entry has its own identity, storage, and Worker contract."""
import json
import tomllib
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from haneka_team import cli

ROOT = Path(__file__).resolve().parents[1]


def test_team_distribution_exports_only_its_own_command():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["name"] == "haneka-team"
    assert project["scripts"] == {"haneka-team": "haneka_team.cli:main"}


def test_team_help_has_product_identity(capsys):
    with pytest.raises(SystemExit) as exit_:
        cli.main(["--help"])
    assert exit_.value.code == 0
    output = capsys.readouterr().out
    assert "usage: haneka-team" in output and "Haneka Team" in output
    assert "worker" in output and "serve" in output


def test_team_service_has_separate_loopback_defaults(tmp_path, monkeypatch):
    old_db = tmp_path / "foreign.db"
    monkeypatch.setenv("BOTTEAM_DB", str(old_db))
    monkeypatch.setenv("BOTTEAM_PORT", "9999")
    monkeypatch.setenv("HANEKA_HOME", str(tmp_path / "agent-home"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    def serve(app, *, host, port):
        assert host == "127.0.0.1"
        assert port == 8877
        assert app.openapi()["info"]["title"] == "Haneka Team API"
        with TestClient(app, base_url="http://127.0.0.1:18877") as client:
            response = client.get("/?server=http://example.test")
            assert response.status_code == 200
            assert "const API = location.origin;" in response.text
            assert "get('server')" not in response.text
            assert client.get("/", headers={"host": "example.test"}).status_code == 400

    monkeypatch.setattr(uvicorn, "run", serve)
    assert cli.main(["serve"]) == 0
    assert (tmp_path / ".local/state/haneka-team/events.db").is_file()
    assert not old_db.exists() and not (tmp_path / "agent-home").exists()


def test_team_worker_only_runs_exact_submitted_delegation(tmp_path, monkeypatch, capsys):
    states = []
    tid = "a" * 32

    def send(request):
        assert request.url.host == "127.0.0.1" and request.url.port == 18877
        if request.method == "GET":
            return httpx.Response(200, json=[
                {"a2a_task_id": "b" * 32, "state": "submitted", "agent_id": "host-agent", "prompt": "other"},
                {"a2a_task_id": tid, "state": "submitted", "agent_id": "host-agent", "prompt": "chosen"},
            ])
        event = json.loads(request.content)
        assert request.url.path == "/gateway/callback" and event["a2a_task_id"] == tid
        states.append(event["state"])
        return httpx.Response(200, json={})

    client = httpx.Client(transport=httpx.MockTransport(send))
    monkeypatch.setattr(cli, "_team_client", lambda: client)

    class TestRunner:
        def __init__(self, app, port, model):
            assert (app, port, model) == (tmp_path, 18000, "fixture-model")

        def run(self, prompt):
            assert prompt == "chosen"
            return "result"

    monkeypatch.setattr(cli, "HostAgentRunner", TestRunner)
    args = ["worker", "run-once", "--team-port", "18877", "--agent-id", "host-agent",
            "--task-id", tid, "--host-app", str(tmp_path), "--model-port", "18000", "--model", "fixture-model"]
    assert cli.main(args) == 0
    assert states == ["working", "completed"]
    assert "completed" in capsys.readouterr().out


def test_execution_pilot_refuses_default_database(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: pytest.fail("server must not start"))
    assert cli.main(["serve", "--local-task-execution"]) == 1
    assert "不能使用默认状态库" in capsys.readouterr().err
    assert not (tmp_path / ".local/state/haneka-team/events.db").exists()


@pytest.mark.parametrize("state", ["working", "completed", "failed"])
def test_counterexample_team_worker_never_restarts_an_existing_execution(state):
    def handler(request):
        assert request.method == "GET"
        return httpx.Response(200, json=[{"a2a_task_id": "a" * 32, "agent_id": "host-agent",
                                          "state": state, "prompt": "unchanged"}])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client, pytest.raises(cli.TeamCLIError):
        cli.run_pending(client, "http://127.0.0.1:18877", "host-agent", "a" * 32, lambda _: pytest.fail("rerun"))
