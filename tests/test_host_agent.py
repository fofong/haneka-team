"""Host App integration: fail closed, isolate state, and exercise the real bundle on demand."""
import json
import os
import plistlib
import shlex
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from fastapi.testclient import TestClient

from haneka_team.cli import run_pending
from haneka_team.host_agent import HostAgentError, HostAgentRunner
from haneka_team.server import create_app


@pytest.fixture
def bundle(tmp_path):
    app = tmp_path / "Host Agent.app"
    cli = app / "Contents/Resources/agent-payload/bin/hermes"
    cli.parent.mkdir(parents=True)
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": "com.nousresearch.hetu-agent", "CFBundleVersion": "0.0.0",
    }))
    return app, cli


def script(cli, code):
    cli.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(code)} \"$@\"\n")
    cli.chmod(0o700)


def test_host_runner_passes_literal_stdin_and_isolates_home(bundle, monkeypatch):
    app, cli = bundle
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-inherited")
    monkeypatch.setenv("HERMES_HOME", "/private/not-the-worker")
    script(cli, """
import json, os, sys
from pathlib import Path
assert os.environ.get('OPENAI_API_KEY') == 'local-only'
assert Path(os.environ['HERMES_HOME']).parent == Path.home()
assert Path(os.environ['HERMES_RUNTIME_DIR']).parent == Path.home()
assert Path.cwd().parent == Path.home()
assert os.environ['HERMES_HOME'] == os.environ['HETU_HOME'] == os.environ['HANEKA_HOME']
assert '--safe-mode' in sys.argv and '--toolsets=,' in sys.argv
assert '--query-file' in sys.argv and 'literal' not in ' '.join(sys.argv)
print(json.dumps({'type':'result','exit_code':0,'text':sys.stdin.read()}))
""")
    runner = HostAgentRunner(app, 8765, "local-model")
    assert runner.run("--literal $(text)\n逐字输入") == "--literal $(text)\n逐字输入"


@pytest.mark.parametrize("code", [
    "print('a banner only')",
    "print('{\"type\":\"result\",\"exit_code\":1,\"text\":\"partial\"}')",
    "print('{\"type\":\"result\",\"exit_code\":0,\"text\":\"partial\"}'); raise SystemExit(1)",
    "print('{\"type\":\"tool_call\"}'); print('{\"type\":\"result\",\"exit_code\":0,\"text\":\"partial\"}')",
    "print('{\"type\":\"result\",\"exit_code\":0,\"text\":\"one\"}'); print('{\"type\":\"result\",\"exit_code\":0,\"text\":\"two\"}')",
])
def test_counterexample_failed_or_ambiguous_cli_output_never_completes(bundle, code):
    app, cli = bundle
    script(cli, code)
    with pytest.raises(HostAgentError):
        HostAgentRunner(app, 8765, "local-model").run("text")


def test_counterexample_missing_bundled_runtime_does_not_use_path(bundle):
    app, _ = bundle
    with pytest.raises(HostAgentError, match="bundle"):
        HostAgentRunner(app, 8765, "local-model")


def test_counterexample_timeout_is_failure(bundle):
    app, cli = bundle
    script(cli, "import time; time.sleep(20)")
    with pytest.raises(HostAgentError, match="timeout"):
        HostAgentRunner(app, 8765, "local-model", timeout=1).run("text")


def group_round(client, task, runner, expected):
    def post(url, **payload):
        r = client.post(url, json=payload)
        r.raise_for_status()
        return r.json()

    aid = "host-agent"
    group = post("/groups", name="宿主适配验收", mode="default_silent")["group_id"]
    post(f"/groups/{group}/members", kind="agent", name=aid)
    post("/gateway/agents", agent_id=aid, endpoint="", token="local-fixture")
    delegation = post("/gateway/delegate", agent_id=aid, botteam_task_id="check-" + group,
                      prompt=task, group_id=group)
    pending = client.get(f"/gateway/agents/{aid}/pending").json()
    assert pending[0]["a2a_task_id"] == delegation["a2a_task_id"]
    state = run_pending(client, "", aid, delegation["a2a_task_id"], runner)
    assert state == ("completed" if expected else "failed")
    out = client.get(f"/gateway/delegations/check-{group}").json()
    assert out["state"] == ("completed" if expected else "failed")
    messages = [m["text"] for m in client.get(f"/groups/{group}/messages").json()]
    assert messages == ([expected] if expected else [])
    assert client.get(f"/gateway/agents/{aid}/pending").json() == []


def test_host_worker_failure_does_not_post_fake_delivery(tmp_path):
    def failed(_):
        raise HostAgentError("private detail")

    with TestClient(create_app(str(tmp_path / "team.db"))) as client:
        group_round(client, "example", failed, None)


def test_real_host_bundle_team_roundtrip(tmp_path):
    path = os.environ.get("HANEKA_TEST_HOST_APP")
    if not path:
        pytest.skip("set HANEKA_TEST_HOST_APP to exercise the actual installed Host App")
    seen = []
    expected = "宿主运行时回传验收"
    task = "合成验收任务：将这一条测试文本带入宿主运行时。"

    class LocalProvider(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, req))
            if self.path != "/v1/chat/completions" or req.get("tools") or req.get("model") != "team-test-model":
                self.send_error(400)
                return
            body = json.dumps({
                "id": "fixture-chat", "object": "chat.completion", "model": "team-test-model",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": expected}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
            }).encode()
            if req.get("stream"):
                head = {"id": "fixture-chat", "object": "chat.completion.chunk", "created": 1,
                        "model": "team-test-model"}
                chunks = [dict(head, choices=[{"index": 0, "delta": {"role": "assistant", "content": expected},
                                             "finish_reason": None}]),
                          dict(head, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])]
                body = ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode()
                content_type = "text/event-stream"
            else:
                content_type = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), LocalProvider) as model:
        thread = Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            assert path is not None
            runner = HostAgentRunner(Path(path), model.server_port, "team-test-model")

            def run_checked(prompt):
                try:
                    return runner.run(prompt)
                except HostAgentError as exc:
                    summary = [(uri, req.get("model"), bool(req.get("tools")), req.get("stream")) for uri, req in seen]
                    pytest.fail(f"{exc}; local model requests: {summary}")

            with TestClient(create_app(str(tmp_path / "team.db"))) as client:
                group_round(client, task, run_checked, expected)
        finally:
            model.shutdown()
            thread.join()
    assert all(uri in {"/api/show", "/v1/chat/completions"} and not req.get("tools") for uri, req in seen)
    completions = [req for uri, req in seen if uri == "/v1/chat/completions"]
    assert len(completions) == 1
    assert any(m.get("content") == task for m in completions[0]["messages"])
