"""Local text-only adapter for the running desktop Agent's bundled CLI."""
from __future__ import annotations

import json
import os
import plistlib
import signal
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

_BUNDLE_ID = "com.nousresearch.hetu-agent"  # observed identity of the legacy desktop shell
_CLI = Path("Contents/Resources/agent-payload/bin/hermes")  # bundle ABI, not a PATH fallback
_MAX_OUTPUT = 512 * 1024


class HostAgentError(RuntimeError):
    pass


class HostAgentRunner:
    def __init__(self, app: Path, model_port: int, model: str, *, timeout: int = 60):
        if type(model_port) is not int or not 1 <= model_port <= 65535:
            raise ValueError("invalid loopback model port")
        if not model.strip() or len(model) > 200 or not model.isprintable():
            raise ValueError("invalid model name")
        if not 1 <= timeout <= 900:
            raise ValueError("invalid timeout")
        app = app.resolve()
        try:
            info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
            cli = (app / _CLI).resolve(strict=True)
            if (not isinstance(info, dict) or info.get("CFBundleIdentifier") != _BUNDLE_ID
                    or not cli.is_relative_to(app) or not cli.is_file() or not os.access(cli, os.X_OK)):
                raise ValueError("unsupported host App")
        except (OSError, ValueError, plistlib.InvalidFileException):
            raise HostAgentError("host Agent bundle has no supported runtime") from None
        self.cli = cli
        self.model_url = f"http://127.0.0.1:{model_port}/v1"
        self.model = model
        self.timeout = timeout

    def run(self, prompt: str) -> str:
        if not prompt.strip() or len(prompt.encode("utf-8")) > 32 * 1024:
            raise HostAgentError("empty or oversized Team prompt")
        with TemporaryDirectory(prefix="haneka-team-agent-") as name, TemporaryFile() as output:
            home = Path(name).resolve()
            agent_home, runtime, workspace = (home / part for part in ("agent-home", "runtime", "work"))
            for directory in (agent_home, runtime, workspace):
                directory.mkdir(mode=0o700)
            env = {
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8", "HOME": str(home),
                "HERMES_HOME": str(agent_home), "HETU_HOME": str(agent_home), "HANEKA_HOME": str(agent_home),
                "HERMES_RUNTIME_DIR": str(runtime), "TMPDIR": name,
                "OPENAI_BASE_URL": self.model_url, "OPENAI_API_KEY": "local-only",
            }
            try:
                with subprocess.Popen([
                    str(self.cli), "chat", "--cli", "--query-file", "-", "--oneshot", "--safe-mode",
                    "--toolsets=,", "--format", "stream-json", "--provider", "custom",
                    "--base-url", self.model_url, f"--model={self.model}", "--max-turns", "1",
                ], stdin=subprocess.PIPE, stdout=output, stderr=subprocess.DEVNULL, cwd=workspace,
                    env=env, start_new_session=True) as proc:
                    try:
                        proc.communicate(prompt.encode("utf-8"), timeout=self.timeout)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        proc.communicate()
                        raise HostAgentError("host Agent timeout") from None
                    if proc.returncode != 0:
                        raise HostAgentError("host Agent process failed")
            except OSError:
                raise HostAgentError("host Agent process unavailable") from None
            output.seek(0)
            return _final_text(output.read(_MAX_OUTPUT + 1))


def _final_text(output: bytes) -> str:
    if len(output) > _MAX_OUTPUT:
        raise HostAgentError("host Agent output exceeded the limit")
    results = []
    try:
        for line in output.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            kind = event.get("type")
            if kind in ("tool_call", "tool_result", "tool_use"):
                raise HostAgentError("host Agent emitted a tool event")
            if kind == "result":
                results.append(event)
    except (AttributeError, ValueError, RecursionError):
        raise HostAgentError("host Agent output is not valid JSONL") from None
    if len(results) != 1:
        raise HostAgentError("host Agent did not return a unique result")
    result = results[0]
    text = result.get("text")
    if (type(result.get("exit_code")) is not int or result["exit_code"] != 0 or result.get("error")
            or not isinstance(text, str) or not text.strip()):
        raise HostAgentError("host Agent did not complete successfully")
    return text.strip()


def complete_delegation(client, gateway: str, delegation: dict, run) -> str:
    """Local trial only; no retries or second terminal callback after a transport error."""
    task_id = delegation["a2a_task_id"]

    def update(state, **extra):
        client.post(f"{gateway}/gateway/callback", json={
            "a2a_task_id": task_id, "state": state, **extra,
        }).raise_for_status()

    update("working")
    try:
        result = run(delegation["prompt"])
    except HostAgentError:
        update("failed", result="宿主 Agent 未完成本次执行。")
        return "failed"
    else:
        update("completed", result=result)
        return "completed"
