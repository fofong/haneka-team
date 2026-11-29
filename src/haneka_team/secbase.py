"""P0 最小安全基座（v2 R3 六项，安全底线前置，不等 P2）。

① IdentityRegistry + GroupAccessGate：身份认证（短期签名 token + 受众绑定）与群组访问隔离
② WorkspaceIsolation：Agent 角色状态/工作目录/凭证按 Agent 命名空间隔离，禁路径逃逸
③ PermissionEngine：工具调用前确定性权限检查（R5：deny 强制拒绝不进审批；ask 发起人工审批；
   allow 在有效授权范围内执行；unknown 默认拒绝；deny 变更走独立策略变更流程）
④ ApprovalCredential：审批凭证 nonce 一次性消费 + 持有者/受众绑定，防重放
⑤ 影子任务副作用隔离：见 shadow.py SideEffectGateway（SF-3 副作用隔离）
⑥ KillSwitch：独立于 Team 的紧急停机（文件态控制面，Team 崩溃/库损坏不影响停机）
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from collections import namedtuple

Decision = namedtuple("Decision", ["effect", "reason", "pattern"])


class AuthError(Exception):
    """认证/凭证类拒绝（签名、过期、受众、持有者、重放）。"""


class AccessDenied(Exception):
    """授权/成员关系类拒绝。"""


class IsolationError(Exception):
    """工作区/凭证隔离违例。"""


class EmergencyStopError(Exception):
    """紧急停机生效中。"""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class _SignedTokenMixin:
    """HMAC-SHA256 签名 token：payload_b64.sig（本地信任域，P2 迁移 Ed25519）。"""

    def _sign(self, payload: dict) -> str:
        body = _b64(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode())
        sig = hmac.new(self._secret, body.encode(), hashlib.sha256).hexdigest()
        return f"{body}.{sig}"

    def _check(self, token: str, aud: str) -> dict:
        try:
            body, sig = token.rsplit(".", 1)
        except ValueError:
            raise AuthError("malformed token")
        expect = hmac.new(self._secret, body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expect):
            raise AuthError("bad signature")
        payload = json.loads(_unb64(body))
        if payload.get("aud") != aud:
            raise AuthError(f"audience mismatch: token aud={payload.get('aud')!r}, want {aud!r}")
        if payload.get("exp", 0) < time.time():
            raise AuthError("token expired")
        return payload


class IdentityRegistry(_SignedTokenMixin):
    """① 身份认证：注册主体，签发短期 token（受众绑定，RFC 8707 理念防跨系统转发）。"""

    def __init__(self, secret: str):
        self._secret = secret.encode()
        self._principals: dict[str, dict] = {}

    def register(self, name: str, kind: str = "human") -> dict:
        if kind not in ("human", "agent", "service"):
            raise AuthError(f"unknown principal kind: {kind}")
        self._principals[name] = {"name": name, "kind": kind}
        return dict(self._principals[name])

    def issue_token(self, name: str, aud: str, ttl: float = 3600) -> str:
        if name not in self._principals:
            raise AuthError(f"unknown principal: {name}")
        p = self._principals[name]
        return self._sign({"sub": p["name"], "kind": p["kind"], "aud": aud,
                           "iat": time.time(), "exp": time.time() + ttl,
                           "jti": secrets.token_hex(8)})

    def verify_token(self, token: str, aud: str) -> dict:
        payload = self._check(token, aud)
        if payload["sub"] not in self._principals:
            raise AuthError(f"unknown principal: {payload['sub']}")
        return {"name": payload["sub"], "kind": payload["kind"], "jti": payload["jti"]}


class GroupAccessGate:
    """① 群组访问隔离：非成员一律拒绝，跨群一律拒绝。"""

    def __init__(self, registry: IdentityRegistry):
        self.registry = registry
        self._members: dict[str, set[str]] = {}

    def add_member(self, group_id: str, name: str) -> None:
        self._members.setdefault(group_id, set()).add(name)

    def remove_member(self, group_id: str, name: str) -> None:
        self._members.get(group_id, set()).discard(name)

    def members(self, group_id: str) -> list[str]:
        return sorted(self._members.get(group_id, set()))

    def assert_member(self, token: str, group_id: str, aud: str) -> dict:
        principal = self.registry.verify_token(token, aud)
        if group_id not in self._members:
            raise AccessDenied(f"unknown group: {group_id}")
        if principal["name"] not in self._members[group_id]:
            raise AccessDenied(f"{principal['name']} is not a member of {group_id}")
        return principal


class WorkspaceIsolation:
    """② 共用核心不共用角色状态：每 Agent 独立 workspace/credentials 命名空间。"""

    def __init__(self, root: str):
        self.root = os.path.realpath(root)
        os.makedirs(self.root, exist_ok=True)

    def _agent_root(self, agent_id: str) -> str:
        if not agent_id or any(c in agent_id for c in "/\\.\x00"):
            raise IsolationError(f"invalid agent id: {agent_id!r}")
        path = os.path.join(self.root, agent_id)
        os.makedirs(path, mode=0o700, exist_ok=True)
        return path

    def workspace_for(self, agent_id: str) -> str:
        ws = os.path.join(self._agent_root(agent_id), "workspace")
        os.makedirs(ws, mode=0o700, exist_ok=True)
        return ws

    def credentials_dir_for(self, agent_id: str) -> str:
        cd = os.path.join(self._agent_root(agent_id), "credentials")
        os.makedirs(cd, mode=0o700, exist_ok=True)
        return cd

    def resolve_within(self, agent_id: str, rel: str) -> str:
        """把相对路径解析到该 Agent 自己的命名空间内；任何逃逸一律拒绝。"""
        if os.path.isabs(rel):
            raise IsolationError(f"absolute path not allowed: {rel!r}")
        base = self._agent_root(agent_id)
        candidate = os.path.realpath(os.path.join(base, rel))
        if candidate != base and not candidate.startswith(base + os.sep):
            raise IsolationError(f"path escapes agent namespace: {rel!r}")
        return candidate


class PermissionEngine:
    """③ 工具调用前确定性权限检查（规则求解器判定，不是 LLM）。

    匹配顺序：managed 层先于 user 层；同层内 deny → ask → allow 首匹配。
    unknown（无规则命中）= 默认拒绝。deny 规则增删必须携带 policy_change_token（独立策略变更流程）。
    """

    _EFFECTS = ("deny", "ask", "allow")
    _LAYERS = ("managed", "user")

    def __init__(self, policy_change_token: str | None = None):
        self._rules: dict[str, dict[str, list[str]]] = {layer: {e: [] for e in self._EFFECTS}
                                                        for layer in self._LAYERS}
        self._policy_token = policy_change_token or secrets.token_hex(16)

    def add_rule(self, effect: str, pattern: str, layer: str = "user") -> None:
        if effect not in self._EFFECTS or layer not in self._LAYERS:
            raise AuthError(f"invalid effect/layer: {effect}/{layer}")
        if pattern not in self._rules[layer][effect]:
            self._rules[layer][effect].append(pattern)

    def remove_rule(self, effect: str, pattern: str, layer: str = "user",
                    policy_change_token: str | None = None) -> None:
        if layer not in self._rules or pattern not in self._rules[layer].get(effect, []):
            raise AuthError(f"rule not found: {layer}/{effect}/{pattern}")
        if effect == "deny" or layer == "managed":
            if not policy_change_token or not hmac.compare_digest(policy_change_token, self._policy_token):
                raise AuthError("deny/managed rule change requires policy_change_token (independent policy flow)")
        self._rules[layer][effect].remove(pattern)

    @staticmethod
    def _matches(pattern: str, action: str) -> bool:
        if pattern.endswith(":*"):
            return action.startswith(pattern[:-1])
        return pattern == action

    def evaluate(self, action: str, args: dict | None = None) -> Decision:
        for layer in self._LAYERS:
            for effect in self._EFFECTS:
                for pattern in self._rules[layer][effect]:
                    if self._matches(pattern, action):
                        return Decision(effect, "rule", f"{layer}:{effect}:{pattern}")
        return Decision("deny", "unknown", None)  # unknown = 默认拒绝


class ApprovalCredential(_SignedTokenMixin):
    """④ 审批凭证：nonce 一次性消费 + 持有者绑定 + 受众绑定 + TTL，防重放/防冒用/防跨系统转发。"""

    def __init__(self, secret: str):
        self._secret = secret.encode()
        self._consumed: set[str] = set()

    def issue(self, approval_id: str, holder: str, aud: str, action_hash: str, ttl: float = 3600) -> str:
        return self._sign({"approval_id": approval_id, "holder": holder, "aud": aud,
                           "action_hash": action_hash, "nonce": secrets.token_hex(12),
                           "iat": time.time(), "exp": time.time() + ttl})

    def redeem(self, token: str, holder: str, aud: str) -> dict:
        payload = self._check(token, aud)
        if payload["holder"] != holder:
            raise AuthError("credential holder mismatch")
        if payload["nonce"] in self._consumed:
            raise AuthError(f"credential replay rejected: nonce already consumed")
        self._consumed.add(payload["nonce"])
        return {"approval_id": payload["approval_id"], "action_hash": payload["action_hash"]}


class KillSwitch:
    """⑥ 紧急停机：独立文件态控制面，不依赖 Team 服务/事件库存活（R8 紧急控制通道）。"""

    def __init__(self, path: str, control_token: str):
        self.path = path
        self._token = control_token
        os.makedirs(os.path.dirname(path), exist_ok=True)

    def _load(self) -> dict:
        if not os.path.exists(self.path):
            return {"active": [], "log": []}
        with open(self.path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _save(self, state: dict) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def _check_token(self, token: str) -> None:
        if not hmac.compare_digest(token or "", self._token):
            raise AuthError("kill switch control token invalid")

    def engage(self, actor: str, token: str, scope: str = "global", reason: str = "") -> dict:
        self._check_token(token)
        state = self._load()
        if scope not in state["active"]:
            state["active"].append(scope)
        state["log"].append({"ts": time.time(), "action": "engage", "actor": actor,
                             "scope": scope, "reason": reason})
        self._save(state)
        return {"active": list(state["active"])}

    def disengage(self, actor: str, token: str, scope: str = "global") -> dict:
        self._check_token(token)
        state = self._load()
        if scope in state["active"]:
            state["active"].remove(scope)
        state["log"].append({"ts": time.time(), "action": "disengage", "actor": actor, "scope": scope})
        self._save(state)
        return {"active": list(state["active"])}

    def engaged(self, agent_id: str) -> bool:
        active = self._load()["active"]
        return "global" in active or f"agent:{agent_id}" in active

    def guard(self, agent_id: str) -> None:
        """Worker/执行器在每次执行前调用；停机生效时抛错，与 Team 状态无关。"""
        if self.engaged(agent_id):
            raise EmergencyStopError(f"emergency stop engaged for {agent_id}")
