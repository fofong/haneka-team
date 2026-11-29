"""只读 Market 状态投影；本轮只支持隔离验收的回环对端。"""
from __future__ import annotations

import json
import re
from uuid import uuid4

import httpx

_WIRE_STATE = {
    "PUBLISHED": "submitted",
    "CLAIMED": "working",
    "IN_PROGRESS": "working",
    "SUBMITTED": "working",
    "SETTLED": "completed",
    "REFUNDED": "rejected",
}
_MAX_RESPONSE = 256 * 1024


class ExchangeUnavailable(RuntimeError):
    """缺失、矛盾或无法验证的响应不能作为交易状态。"""


class ExchangeProjection:
    def __init__(self, port: int, peer_token: str, bindings: dict[str, str], *, transport=None):
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("invalid loopback port")
        if not re.fullmatch(r"[!-~]+", peer_token):
            raise ValueError("invalid peer token")
        if any(not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", alias)
               or not re.fullmatch(r"[0-9a-f]{16}(?:[0-9a-f]{16})?", task_id)
               for alias, task_id in bindings.items()):
            raise ValueError("invalid fixture binding")
        self._url = f"http://127.0.0.1:{port}/a2a"
        self._peer_token = peer_token
        self._bindings = dict(bindings)
        self._transport = transport

    @property
    def aliases(self) -> tuple[str, ...]:
        return tuple(self._bindings)

    def get(self, alias: str) -> dict[str, str]:
        task_id = self._bindings[alias]
        rid = uuid4().hex
        request = {"jsonrpc": "2.0", "id": rid, "method": "tasks/get", "params": {"id": task_id}}
        try:
            with (
                httpx.Client(timeout=2, trust_env=False, follow_redirects=False,
                             transport=self._transport) as client,
                client.stream("POST", self._url, json=request, headers={
                    "Authorization": f"Bearer {self._peer_token}", "Accept-Encoding": "identity",
                }) as response,
            ):
                response.raise_for_status()
                data = bytearray()
                for chunk in response.iter_bytes():
                    if len(data) + len(chunk) > _MAX_RESPONSE:
                        raise ValueError("response too large")
                    data.extend(chunk)
            payload = self._parse(data, rid, task_id)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, RecursionError):
            raise ExchangeUnavailable("Task Exchange unavailable") from None
        return payload

    @staticmethod
    def _parse(data: bytearray, rid: str, task_id: str) -> dict[str, str]:
        envelope = json.loads(data)
        if envelope["jsonrpc"] != "2.0" or envelope["id"] != rid or "error" in envelope:
            raise ValueError("invalid JSON-RPC envelope")
        task = envelope["result"]
        status = task["metadata"]["bounty_status"]
        if task["id"] != task_id or task["status"]["state"] != _WIRE_STATE[status]:
            raise ValueError("inconsistent task state")
        return {"task_id": task_id, "status": status}
