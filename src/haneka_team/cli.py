"""Haneka Team's public command; Agent runtimes remain execution backends."""
from __future__ import annotations

import argparse
import re
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import httpx

from .host_agent import HostAgentError, HostAgentRunner, complete_delegation
from .model_route import ModelEndpoint, ModelRouteError, select_model
from .model_settings import CloudGatewayRunner, ModelSettings, choose_managed_model
from .native_core import NativeCoreRunner


class TeamCLIError(RuntimeError):
    pass


def _port(text: str) -> int:
    if not re.fullmatch(r"[0-9]{1,5}", text) or not 1 <= int(text) <= 65535:
        raise argparse.ArgumentTypeError("expected a port from 1 to 65535")
    return int(text)


def _agent_id(text: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", text):
        raise argparse.ArgumentTypeError("expected a Team Worker ID")
    return text


def _task_id(text: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", text):
        raise argparse.ArgumentTypeError("expected a Team task ID (32 lowercase hex characters)")
    return text


def _version() -> str:
    try:
        return version("haneka-team")
    except PackageNotFoundError:
        return "source checkout"


def _team_client() -> httpx.Client:
    return httpx.Client(timeout=5, trust_env=False, follow_redirects=False)


def run_pending(client, gateway: str, agent_id: str, task_id: str, run) -> str:
    response = client.get(f"{gateway}/gateway/agents/{agent_id}/pending")
    response.raise_for_status()
    pending = response.json()
    if not isinstance(pending, list):
        raise TeamCLIError("invalid response from the Team server")
    matches = [d for d in pending if isinstance(d, dict) and d.get("a2a_task_id") == task_id]
    if len(matches) != 1:
        raise TeamCLIError("no unique matching Team delegation")
    item = matches[0]
    if (item.get("state") != "submitted" or item.get("agent_id") != agent_id
            or not isinstance(item.get("prompt"), str)):
        raise TeamCLIError("the selected Team delegation is not ready to run")
    return complete_delegation(client, gateway, item, run)


def run_group_task(client, gateway: str, agent_id: str, task_id: str, run) -> str:
    base = f"{gateway}/local/task-execution"
    claim = client.post(f"{base}/tasks/{task_id}/claim", json={"agent_id": agent_id}).raise_for_status().json()
    if (not isinstance(claim, dict) or claim.get("task_id") != task_id or claim.get("agent_id") != agent_id
            or not _matches_hex(claim.get("run_id"), 32) or not _matches_hex(claim.get("claim_token"), 64)
            or not isinstance(claim.get("brief"), str) or not claim["brief"].strip()):
        raise TeamCLIError("认领回执与任务不符；未执行，请核对 Team 状态")
    try:
        result = run(claim["brief"])
        if not isinstance(result, str) or not result.strip() or len(result) > 65536:
            raise HostAgentError("结果为空或超出回执大小限制")
        body = {"claim_token": claim["claim_token"], "outcome": "completed", "result": result}
        expected = ("awaiting_acceptance", "completed")
    except HostAgentError:
        body = {"claim_token": claim["claim_token"], "outcome": "failed"}
        expected = ("failed",)
    receipt = client.post(f"{base}/runs/{claim['run_id']}/finish", json=body).raise_for_status().json()
    if (not isinstance(receipt, dict) or receipt.get("task_id") != task_id
            or receipt.get("run_id") != claim["run_id"] or receipt.get("status") not in expected):
        raise TeamCLIError("无法确认执行回执；请查看任务详情，不要重新执行")
    return receipt["status"]


def _matches_hex(value: object, length: int) -> bool:
    return isinstance(value, str) and len(value) == length and re.fullmatch(r"[0-9a-f]+", value) is not None


def _core_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--team-port", required=True, type=_port)
    parser.add_argument("--core-root", type=Path, help="本机或内网执行所需的可信 Haneka Agent 开发树")
    parser.add_argument("--local-url", help="可选，本机 127.0.0.1 OpenAI 兼容地址（以 /v1 结尾）")
    parser.add_argument("--local-model")
    parser.add_argument("--server-url", help="可选，内网共享推理地址（以 /v1 结尾）")
    parser.add_argument("--server-model")
    parser.add_argument("--allow-server-fallback", action="store_true", help="仅准许本单在本机预检失败时走服务端；云端仍需单独授权")
    parser.add_argument("--use-model-settings", action="store_true", help="读取该本机 Team 实例保存的模型接入配置")
    parser.add_argument("--allow-cloud", action="store_true", help="准许本单经已绑定的云端计量网关发送内容并消费任务点")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="haneka-team", description="Haneka Team — 协作服务与任务委派")
    parser.add_argument("--version", action="version", version=f"haneka-team {_version()}")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="启动本机 Haneka Team 服务")
    serve.add_argument("--port", type=_port, default=8877, help="回环监听端口（默认 8877）")
    serve.add_argument("--db", type=Path, help="Team 数据库（默认 ~/.local/state/haneka-team/events.db）")
    serve.add_argument("--local-task-execution", action="store_true", help="开启回环群任务文本执行试点（须显式指定隔离 --db）")
    serve.add_argument("--model-settings", type=Path, help="开启本机模型管理；指定独立 JSON 配置文件")
    db_cmd = commands.add_parser("db", help="数据库迁移（Alembic）")
    db_actions = db_cmd.add_subparsers(dest="action", required=True)
    db_up = db_actions.add_parser("upgrade", help="升级到 head")
    db_cur = db_actions.add_parser("current", help="显示当前 schema 版本")
    db_down = db_actions.add_parser("downgrade-base", help="回滚到 base（危险：删表）")
    for _p in (db_up, db_cur, db_down):
        _p.add_argument("--db", required=True, type=Path, help="目标 SQLite 库")
    worker = commands.add_parser("worker", help="Haneka Team Worker 本机演练")
    actions = worker.add_subparsers(dest="action", required=True)
    once = actions.add_parser("run-once", help="只执行一条明确指定的待处理委派")
    once.add_argument("--team-port", required=True, type=_port)
    once.add_argument("--agent-id", required=True, type=_agent_id)
    once.add_argument("--task-id", required=True, type=_task_id, help="Team 委派的 a2a_task_id")
    once.add_argument("--host-app", required=True, type=Path, help="已核实的 Haneka Agent 宿主 App 路径")
    once.add_argument("--model-port", required=True, type=_port, help="宿主使用的本机模型端口")
    once.add_argument("--model", required=True, help="本机执行端模型名（非 Team 模型配置）")
    core = actions.add_parser("run-core-once", help="用 Haneka Agent 核心执行一条本机只读文本委派")
    _core_options(core)
    core.add_argument("--agent-id", required=True, type=_agent_id)
    core.add_argument("--task-id", required=True, type=_task_id)
    group = actions.add_parser("run-group-task", help="执行指定群任务并提交文本交付（不自动验收）")
    _core_options(group)
    group.add_argument("--assignee", required=True, help="群任务的 Agent 成员名称，精确匹配")
    group.add_argument("--group-task-id", required=True, type=_task_id, help="群任务 ID，不是 A2A 委派 ID")
    args = parser.parse_args(argv)

    try:
        if args.command == "serve":
            import uvicorn

            from .server import create_app

            default_db = (Path.home() / ".local/state/haneka-team/events.db").resolve()
            db = (args.db or default_db).expanduser().resolve()
            if args.local_task_execution and (args.db is None or db == default_db):
                raise TeamCLIError("本机执行试点须显式指定独立的 --db，不能使用默认状态库")
            db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            settings = ModelSettings(args.model_settings.expanduser().resolve()) if args.model_settings else None
            if settings is not None and settings.path == db:
                raise TeamCLIError("模型配置文件必须与事件库分开")
            uvicorn.run(create_app(str(db), local_only=True, local_task_execution=args.local_task_execution,
                                   model_settings=settings),
                        host="127.0.0.1", port=args.port)
            return 0
        if args.command == "db":
            from . import migrate

            path = str(args.db.expanduser().resolve())
            if args.action == "upgrade":
                migrate.upgrade(path)
                print(f"schema=head current={migrate.current(path)}")
            elif args.action == "current":
                print(migrate.current(path) or "(no version stamped)")
            else:
                migrate.downgrade(path, "base")
                print("downgraded to base")
            return 0
        with _team_client() as client:
            gateway = f"http://127.0.0.1:{args.team_port}"
            if args.action in ("run-core-once", "run-group-task"):
                if args.allow_cloud and args.action != "run-group-task":
                    raise TeamCLIError("云端计费仅支持具备原子认领的 run-group-task")
                if args.use_model_settings:
                    if any(v is not None for v in (args.local_url, args.local_model, args.server_url, args.server_model)):
                        raise TeamCLIError("--use-model-settings 不能混用显式模型参数")
                    saved = client.get(gateway + "/local/model-settings").raise_for_status().json()
                    endpoint = choose_managed_model(client, saved, allow_fallback=args.allow_server_fallback,
                                                    allow_cloud=args.allow_cloud)
                else:
                    if args.allow_cloud:
                        raise TeamCLIError("云端计量模式须使用 --use-model-settings")
                    endpoints = []
                    for kind, url, model in (("local", args.local_url, args.local_model),
                                             ("server", args.server_url, args.server_model)):
                        if bool(url) != bool(model):
                            raise TeamCLIError(f"--{kind}-url 与 --{kind}-model 须成对配置")
                        endpoints.append(ModelEndpoint.from_url(url, model, kind) if url else None)
                    endpoint = select_model(client, *endpoints, allow_fallback=args.allow_server_fallback)
                if endpoint.kind == "cloud":
                    runner = CloudGatewayRunner(client, endpoint)
                else:
                    if args.core_root is None:
                        raise TeamCLIError("本机和内网执行需要 --core-root")
                    runner = NativeCoreRunner(args.core_root, endpoint)
                route = {"local": "本机", "server": "内网共享服务端", "cloud": "云端计量网关"}[endpoint.kind]
                print(f"Haneka Team Worker 模型路由：{route}")
            else:
                runner = HostAgentRunner(args.host_app, args.model_port, args.model)
            if args.action == "run-group-task":
                task_id = args.group_task_id
                state = run_group_task(client, gateway, args.assignee, task_id, runner.run)
            else:
                task_id = args.task_id
                state = run_pending(client, gateway, args.agent_id, task_id, runner.run)
        print(f"Haneka Team Worker: {task_id} {state}")
        return 0 if state in ("completed", "awaiting_acceptance") else 1
    except (TeamCLIError, HostAgentError, ModelRouteError) as exc:
        print(f"haneka-team: {exc}", file=sys.stderr)
    except httpx.HTTPError:
        print("haneka-team: Team server request failed; confirm task state before retrying", file=sys.stderr)
    except (OSError, ValueError):
        print("haneka-team: invalid local configuration or response", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
