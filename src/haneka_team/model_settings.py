"""Local inference profiles and a narrowly scoped, metered cloud adapter."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from threading import RLock
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .host_agent import HostAgentError
from .model_route import ModelEndpoint, ModelRouteError, inspect_model

KINDS = ("local", "server", "cloud")


def parse_endpoint(kind: str, profile: dict) -> ModelEndpoint:
    if not isinstance(profile, dict) or set(profile) != {"url", "model"}:
        raise ValueError("只接受服务地址与模型 ID")
    url, model = profile["url"], profile["model"]
    if (not isinstance(url, str) or len(url) > 500 or not isinstance(model, str)
            or not model.strip() or model != model.strip() or len(model) > 200 or not model.isprintable()):
        raise ValueError("请填写有效的服务地址与模型 ID")
    if kind not in KINDS:
        raise ValueError("未知模型类型")
    if kind != "cloud":
        try:
            return ModelEndpoint.from_url(url, model, kind)
        except ValueError:
            raise ValueError("本机只接受 127.0.0.1；内网只接受私有 IPv4；地址须以 /v1 结尾") from None
    if not url.isascii() or any(c.isspace() or not c.isprintable() for c in url):
        raise ValueError("云端须经本机计量网关，填写 http://127.0.0.1:端口/v1/team-model")
    parts = urlsplit(url)
    if (parts.scheme != "http" or not parts.port or parts.netloc != f"127.0.0.1:{parts.port}"
            or parts.path.rstrip("/") != "/v1/team-model" or "?" in url or "#" in url):
        raise ValueError("云端须经本机计量网关，填写 http://127.0.0.1:端口/v1/team-model")
    return ModelEndpoint(f"http://127.0.0.1:{parts.port}/v1/team-model", model, kind)


def validate_profiles(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != set(KINDS):
        raise ValueError("模型配置损坏，未降级到其他服务")
    return {kind: as_profile(parse_endpoint(kind, p)) if p is not None else None for kind, p in value.items()}


def as_profile(endpoint: ModelEndpoint) -> dict[str, str]:
    return {"url": endpoint.url, "model": endpoint.model}


class ModelSettings:
    def __init__(self, path: Path):
        self.path = path
        self._lock = RLock()

    def read(self) -> dict:
        with self._lock:
            try:
                text = self.path.read_text(encoding="utf-8")
            except FileNotFoundError:
                return dict.fromkeys(KINDS)
            return validate_profiles(json.loads(text))

    def update(self, kind: str, profile: dict | None) -> dict:
        if kind not in KINDS:
            raise ValueError("未知模型类型")
        endpoint = parse_endpoint(kind, profile) if profile is not None else None
        with self._lock:
            current = self.read()
            current[kind] = as_profile(endpoint) if endpoint else None
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            staging = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".models-",
                                                 dir=self.path.parent, delete=False) as f:
                    staging = Path(f.name)
                    json.dump(current, f, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(staging, self.path)
            finally:
                if staging is not None:
                    staging.unlink(missing_ok=True)
            return current


def _cloud_headers(endpoint: ModelEndpoint) -> dict[str, str]:
    port = os.environ.get("HANEKA_TEAM_CLOUD_GATEWAY_PORT")
    credential = os.environ.get("HANEKA_TEAM_CLOUD_GATEWAY_TOKEN", "")
    if (port != str(urlsplit(endpoint.url).port) or not credential or not credential.isascii()
            or not credential.isprintable() or any(c.isspace() for c in credential)):
        raise ModelRouteError("cloud_unbound", "云端计量网关未绑定授权凭证；不会发送任务")
    return {"Authorization": "Bearer " + credential}


def check_profile(client: httpx.Client, endpoint: ModelEndpoint) -> str:
    if endpoint.kind != "cloud":
        return inspect_model(client, endpoint)
    try:
        headers = _cloud_headers(endpoint)
    except ModelRouteError:
        return "unbound"
    try:
        response = client.get(endpoint.url + "/status", headers=headers, follow_redirects=False)
        if response.status_code in (401, 403):
            return "unauthorized"
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or data.get("enabled") is not True:
            return "down"
        if data.get("model") != endpoint.model:
            return "model_missing"
        if data.get("mode") == "cloud":
            return "gateway_configured"
        if data.get("mode") == "synthetic":
            return "gateway_synthetic"
        return "down"
    except (httpx.HTTPError, ValueError, RecursionError):
        return "down"


def choose_managed_model(client: httpx.Client, profiles: dict, *, allow_fallback: bool,
                         allow_cloud: bool) -> ModelEndpoint:
    saved = validate_profiles(profiles)
    if saved["local"]:
        endpoint = parse_endpoint("local", saved["local"])
        local = check_profile(client, endpoint)
        if local == "ready":
            return endpoint
        if local == "loading":
            raise ModelRouteError("local_loading", "本机模型正在加载，未切换到服务端")
        if not allow_fallback:
            raise ModelRouteError("consent_required", "本机模型不可用；本单未授权回退")
    for kind in ("server", "cloud"):
        if not saved[kind]:
            continue
        endpoint = parse_endpoint(kind, saved[kind])
        if kind == "cloud" and not allow_cloud:
            raise ModelRouteError("cloud_consent", "云端任务将发送至计量网关；本单须明确允许云端计费")
        state = check_profile(client, endpoint)
        if state in ("ready", "gateway_configured", "gateway_synthetic"):
            return endpoint
        if state in ("unbound", "unauthorized"):
            raise ModelRouteError("cloud_auth", "请检查云端计量网关的授权绑定")
        raise ModelRouteError("service_unavailable", "已配置的服务端或所选模型不可用；未再切换")
    raise ModelRouteError("unconfigured", "未配置可用模型，请在 Haneka Team 设置中配置")


class CloudGatewayRunner:
    def __init__(self, client: httpx.Client, endpoint: ModelEndpoint):
        self.client, self.endpoint = client, endpoint
        self.headers = _cloud_headers(endpoint)

    def run(self, prompt: str) -> str:
        try:
            response = self.client.post(self.endpoint.url + "/chat", headers=self.headers,
                                        json={"model": self.endpoint.model, "allow_paid": True, "prompt": prompt},
                                        timeout=75, follow_redirects=False)
            response.raise_for_status()
            data = response.json()
            text = data["text"]
            cost = data["cost"]
            if (not isinstance(text, str) or not text.strip() or data.get("model") != self.endpoint.model
                    or type(cost) is not int or cost < 0):
                raise ValueError("invalid cloud receipt")
            return text.strip()
        except (httpx.HTTPError, ValueError, KeyError, TypeError, RecursionError):
            raise HostAgentError("云端计量网关未确认成果；不自动重试或改用其他模型") from None


class ProfileIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(max_length=500)
    model: str = Field(max_length=200)


def install_model_routes(app: FastAPI, settings: ModelSettings) -> None:
    prefix = "/local/model-settings"

    def guard(request: Request, *, write: bool = False) -> None:
        origin = request.headers.get("origin")
        same = origin == f"http://{request.headers.get('host')}"
        if (origin is not None and not same) or (write and (
                not same or request.headers.get("x-haneka-model-settings") != "1")):
            raise HTTPException(403, "模型管理只接受本机同源设置页的操作")

    def reply(data):
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @app.get(prefix)
    def list_profiles(request: Request):
        guard(request)
        try:
            return reply(settings.read())
        except (OSError, ValueError, RecursionError):
            raise HTTPException(409, "本机模型配置不可读；未改用其他服务") from None

    @app.get(prefix + "/server/status")
    def shared_model_status(request: Request):
        guard(request)
        try:
            profile = settings.read()["server"]
        except (OSError, ValueError, RecursionError):
            raise HTTPException(409, "本机模型配置不可读；未改用其他服务") from None
        if profile is None:
            return reply({"state": "unconfigured", "profile": None})
        with httpx.Client(timeout=5, trust_env=False, follow_redirects=False) as client:
            state = check_profile(client, parse_endpoint("server", profile))
        return reply({"state": state, "profile": profile})

    @app.put(prefix + "/{kind}")
    def save_profile(kind: str, body: ProfileIn, request: Request):
        guard(request, write=True)
        try:
            return reply(settings.update(kind, body.model_dump()))
        except json.JSONDecodeError:
            raise HTTPException(409, "模型配置文件损坏") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except OSError:
            raise HTTPException(409, "无法保存本机模型配置") from None

    @app.delete(prefix + "/{kind}")
    def remove_profile(kind: str, request: Request):
        guard(request, write=True)
        try:
            return reply(settings.update(kind, None))
        except (OSError, ValueError, RecursionError):
            raise HTTPException(409, "无法删除本机模型配置") from None

    @app.post(prefix + "/{kind}/probe")
    def probe_profile(kind: str, body: ProfileIn, request: Request):
        guard(request, write=True)
        try:
            endpoint = parse_endpoint(kind, body.model_dump())
        except ValueError:
            raise HTTPException(422, "请检查服务类型、地址和模型 ID") from None
        with httpx.Client(timeout=5, trust_env=False, follow_redirects=False) as client:
            return reply({"state": check_profile(client, endpoint)})
