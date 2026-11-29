"""Text-pilot model selection. Endpoints come from operator configuration, not tasks."""
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
from urllib.parse import urlsplit

import httpx

_LAN = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


class ModelRouteError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ModelEndpoint:
    url: str
    model: str
    kind: str

    @classmethod
    def from_url(cls, url: str, model: str, kind: str):
        if not url.isprintable() or any(c.isspace() for c in url):
            raise ValueError("invalid model URL")
        parts = urlsplit(url)
        if (parts.scheme != "http" or not parts.hostname or parts.username is not None
                or parts.path.rstrip("/") != "/v1" or "?" in url or "#" in url
                or parts.port == 0 or kind not in {"local", "server"}):
            raise ValueError("expected an explicit model endpoint ending in /v1")
        ip = IPv4Address(parts.hostname)
        if kind == "local" and ip != IPv4Address("127.0.0.1"):
            raise ValueError("local endpoint must be 127.0.0.1")
        if kind == "server" and not any(ip in block for block in _LAN):
            raise ValueError("shared model must use private IPv4")
        if not model.strip() or len(model) > 200 or not model.isprintable():
            raise ValueError("invalid model name")
        return cls(f"http://{ip}:{parts.port or 80}/v1", model, kind)


def inspect_model(client: httpx.Client, endpoint: ModelEndpoint) -> str:
    try:
        response = client.get(endpoint.url + "/models", follow_redirects=False)
        if response.status_code == 503 and response.headers.get("Retry-After"):
            return "loading"
        if response.status_code in (401, 403):
            return "unauthorized"
        response.raise_for_status()
        body = response.json()
        if isinstance(body, dict) and isinstance(body.get("data"), list):
            return "ready" if any(isinstance(item, dict) and item.get("id") == endpoint.model
                                  for item in body["data"]) else "model_missing"
    except (httpx.HTTPError, ValueError, RecursionError):
        pass
    return "down"


def select_model(client: httpx.Client, local: ModelEndpoint | None, server: ModelEndpoint | None,
                 *, allow_fallback: bool = False) -> ModelEndpoint:
    """Choose before sending task text; callers must not re-route failed inference."""
    if local is not None:
        state = inspect_model(client, local)
        if state == "ready":
            return local
        if state == "loading":
            raise ModelRouteError("local_loading", "本机模型正在加载，请稍后重试；未改用服务端。")
        if server is None:
            raise ModelRouteError("local_unavailable", "配置的本机模型不可用，请核对端点与模型名。")
        if allow_fallback is not True:
            raise ModelRouteError("consent_required", "本机模型不可用；改用共享服务端需要明确授权。")
    if server is None or inspect_model(client, server) != "ready":
        raise ModelRouteError("server_unavailable", "未配置可用的服务端模型，请核对端点与模型名。")
    return server
