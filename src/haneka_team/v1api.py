"""F1 契约面 /v1 —— 前端规范 §7.1/§7.2/§7.3 的 P0 缺口落地（api_mapping §6）。

与旧根路径面并行共存（旧面继续服务旧客户端，不动 :8877 生产）：
- 服务端认证：/v1/login（口令校验，不泄露账号存在性）+ /v1/me（Bearer 短期受众绑定 token，
  复用 P0 secbase.IdentityRegistry）；/v1 面身份一律取认证主体，请求体自声明身份一律 422。
- /v1/bootstrap：账号/环境/同步范围初始化快照。
- /v1/conversations/{gid}/messages：游标分页（group_seq 游标）+ clientMessageId 幂等
  （同键同体幂等回放、同键异体 409 CONFLICT）；空文本 400、不存在群 404。
- /v1/conversations/{gid}/events：REST 快照（高水位 + 截断标记）。
- /v1/ws/{gid}：认证 + hello 协商帧（protocol_version/high_water）+ EventEnvelope 续传
  （protocolVersion/streamId/eventId/seq 字符串/conversationId/occurredAt）。

授权边界：仅 P0 隔离开发/Preview；口令与 token 密钥落数据目录（0600），生产启用属 P1。
"""
from __future__ import annotations

import asyncio
import os
import secrets
import time
from pathlib import Path
from threading import BoundedSemaphore, RLock, get_ident

from fastapi import BackgroundTasks, FastAPI, Header, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from .events import EventStore, IdempotencyConflict
from .host_agent import HostAgentError
from .model_route import ModelRouteError
from .tasks import InvalidTaskTransition
from .secbase import AuthError, IdentityRegistry
from .arbitration import MODES
from .jobs import JobQueue

PROTOCOL_VERSION = "haneka-team/1.0"
TOKEN_AUD = "haneka-team-v1"
TOKEN_TTL = 12 * 3600


class V1Error(Exception):
    def __init__(self, status: int, code: str):
        self.status, self.code = status, code


class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    secret: str


class V1MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # 身份不接受自声明：sender 等字段出现即 422
    text: str
    reply_to: str | None = None
    client_message_id: str | None = None


class V1TaskCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    group_id: str = Field(min_length=1, max_length=128)
    assignee: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=160)
    brief: str = Field(min_length=1, max_length=10000)
    client_task_id: str = Field(min_length=1, max_length=128)


class V1RemarkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    remark: StrictStr = Field(max_length=40)


class V1MemberPrefsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pinned: StrictBool | None = None
    muted: StrictBool | None = None


class V1FriendRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to: str = Field(min_length=1, max_length=80)


class V1ReadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seq: int | None = Field(default=None, ge=0)


class V1SkillIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    skill_id: str | None = Field(default=None, max_length=80)
    name: str = Field(min_length=1, max_length=64)
    instructions: str = Field(default="", max_length=2000)
    enabled: bool = True


class V1AgentRoleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    persona: str = Field(default="", max_length=2000)
    duty: str = Field(default="", max_length=2000)
    capabilities: list[str] = Field(default_factory=list, max_length=20)
    skills: list[V1SkillIn] = Field(default_factory=list, max_length=20)


class V1AgentRolePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=80)
    persona: str | None = Field(default=None, max_length=2000)
    duty: str | None = Field(default=None, max_length=2000)
    capabilities: list[str] | None = Field(default=None, max_length=20)
    skills: list[V1SkillIn] | None = Field(default=None, max_length=20)


class V1AgentRoleMemoryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=4000)


class V1GroupCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    mode: str = "free_discussion"
    role_ids: list[str] = Field(default_factory=list, max_length=20)


class V1GroupMemberIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role_id: str = Field(min_length=1, max_length=80)


def install_v1(app: FastAPI, store: EventStore, groups, numbers, friends, credits, tasks, approvals,
               *, login_secret: str | None = None, data_dir: Path | None = None,
               local_task_execution: bool = False, group_reply=None,
               agent_roles=None, memories=None, local_agent_roles: bool = False,
               jobs: JobQueue | None = None) -> None:
    secret_file = (data_dir or Path(".")) / "v1_auth.secret"
    if secret_file.exists():
        token_secret = secret_file.read_text().strip()
    else:
        token_secret = secrets.token_hex(32)
        secret_file.parent.mkdir(parents=True, exist_ok=True)
        secret_file.write_text(token_secret)
        os.chmod(secret_file, 0o600)
    identity = IdentityRegistry(token_secret)
    app.state.v1_identity = identity
    app.state.v1_auth_mode = "dev" if login_secret is None else "secret"

    @app.exception_handler(V1Error)
    async def _v1_error(_, exc: V1Error):
        return JSONResponse({"error": exc.code}, status_code=exc.status)

    def _bearer(authorization: str | None) -> dict:
        if not authorization or not authorization.startswith("Bearer "):
            raise V1Error(401, "AUTH_REQUIRED")
        try:
            return identity.verify_token(authorization.removeprefix("Bearer ").strip(), TOKEN_AUD)
        except AuthError:
            raise V1Error(401, "AUTH_REQUIRED")

    # ---- 登录 / 身份 ----
    @app.post("/v1/login")
    def v1_login(body: LoginIn):
        name = body.name.strip()
        if not name:
            raise V1Error(401, "invalid_credentials")
        if login_secret is not None and not secrets.compare_digest(body.secret, login_secret):
            # 未知主体与错口令同码同体：不泄露账号存在性
            raise V1Error(401, "invalid_credentials")
        identity.register(name, kind="human")
        return {"token": identity.issue_token(name, TOKEN_AUD, ttl=TOKEN_TTL),
                "auth_mode": app.state.v1_auth_mode, "protocol_version": PROTOCOL_VERSION}

    @app.get("/v1/me")
    def v1_me(authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        return {"name": p["name"], "kind": p["kind"],
                "protocol_version": PROTOCOL_VERSION}

    # ---- 快照 ----
    def _is_member(gid: str, name: str) -> bool:
        return name in {m["name"] for m in groups.members(gid)}

    def _conversation(gid: str, viewer: str | None = None) -> dict:
        g = groups._groups[gid]
        msgs = groups.messages(gid)
        last = msgs[-1] if msgs else None
        name = g.get("name")
        if g.get("direct_humans") and viewer in g["direct_humans"]:
            # QQ 语义：人类私聊窗口对每个 viewer 显示对方名字（备注名优先）
            other = next(n for n in g["direct_humans"] if n != viewer)
            name = friends.remark_of(viewer, other) or other
        out = {"conversation_id": gid, "name": name, "mode": g.get("mode"),
               "conversation_type": g.get("conversation_type", "group"),
               "group_number": numbers.assign("group", gid),
               "members_count": len(groups.members(gid)),
               "unread_count": groups.unread_count(gid, viewer) if viewer else 0,
               "pinned": groups.member_prefs(gid, viewer)["pinned"] if viewer else False,
               "muted": groups.member_prefs(gid, viewer)["muted"] if viewer else False,
               "last_message": ({"sender": last["sender"],
                                 "text": "消息已撤回" if last.get("recalled") else last["text"][:80],
                                 "created_at": last.get("created_at")} if last else None)}
        if g.get("announcement"):
            out["announcement"] = g["announcement"]
        return out

    def _conversation_visible(gid: str, name: str) -> bool:
        group = groups._groups[gid]
        if group.get("conversation_type") != "direct":
            return _is_member(gid, name)
        if group.get("direct_humans"):
            return name in group["direct_humans"] and _is_member(gid, name)
        return (group.get("direct_owner") == name
                and any(m.get("role_id") == group.get("direct_role_id")
                        for m in groups.members(gid)))

    @app.get("/v1/bootstrap")
    def v1_bootstrap(authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        try:
            from importlib.metadata import version
            server_version = version("haneka-team")
        except Exception:
            server_version = "dev"
        return {"protocol_version": PROTOCOL_VERSION, "server_version": server_version,
                "auth_mode": app.state.v1_auth_mode,
                "me": {"name": p["name"]},
                "server_time": time.time(),
                "features": {"task_intake": local_task_execution, "group_reply": group_reply is not None,
                             "agent_role_management": local_agent_roles},
                "conversations": [_conversation(gid, p["name"]) for gid in groups._groups
                                  if _conversation_visible(gid, p["name"])],
                "friends": [dict(f, qq_number=numbers.assign("member", f["name"]))
                            for f in friends.list_for(p["name"])],
                "friend_requests": {"incoming": friends.incoming_for(p["name"]),
                                    "outgoing": friends.outgoing_for(p["name"])},
                "credits": {"name": p["name"], "balance": credits.balance_of(p["name"])}}

    @app.get("/v1/conversations")
    def v1_conversations(authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        return [_conversation(gid, p["name"]) for gid in groups._groups
                if _conversation_visible(gid, p["name"])]

    @app.post("/v1/conversations/{gid}/read")
    def v1_mark_read(gid: str, body: V1ReadIn,
                     authorization: str | None = Header(default=None)):
        """已读回执：把当前主体的已读水位推到 seq（缺省=群头）。只增不减，幂等。"""
        p = _bearer(authorization)
        _require_member(gid, p["name"])
        return {"ok": True, "last_read": groups.mark_read(gid, p["name"], body.seq)}

    @app.patch("/v1/conversations/{gid}/member-prefs")
    def v1_set_member_prefs(gid: str, body: V1MemberPrefsIn,
                            authorization: str | None = Header(default=None)):
        """per-user 会话偏好：置顶 pinned / 免打扰 muted（成员级，互不影响他人）。"""
        p = _bearer(authorization)
        _require_member(gid, p["name"])
        return groups.set_member_prefs(gid, p["name"], pinned=body.pinned, muted=body.muted)

    # ---- 人类好友：搜索 / 双向请求 / 私聊 ----

    @app.get("/v1/users")
    def v1_users(q: str = "", authorization: str | None = Header(default=None)):
        """人类用户目录（预览环境=同机已登录主体），排除自己，支持名字子串过滤。"""
        p = _bearer(authorization)
        query = q.strip().lower()
        out = []
        for name, principal in sorted(identity._principals.items()):
            if principal["kind"] != "human" or name == p["name"]:
                continue
            if query and query not in name.lower():
                continue
            out.append({"name": name, "qq_number": numbers.assign("member", name)})
        return out

    @app.get("/v1/friends")
    def v1_friends(authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        return [{"name": f["name"], "kind": f.get("kind", "human"),
                 "remark": f.get("remark", ""),
                 "qq_number": numbers.assign("member", f["name"])}
                for f in friends.list_for(p["name"])]

    @app.get("/v1/friend-requests")
    def v1_friend_requests(authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        return {"incoming": friends.incoming_for(p["name"]),
                "outgoing": friends.outgoing_for(p["name"])}

    @app.post("/v1/friend-requests")
    def v1_friend_request(body: V1FriendRequestIn,
                          authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        to = body.to.strip()
        if to == p["name"]:
            raise V1Error(400, "CANNOT_ADD_SELF")
        if identity._principals.get(to, {}).get("kind") != "human":
            raise V1Error(404, "UNKNOWN_USER")
        try:
            return friends.request(p["name"], to)
        except ValueError as exc:
            message = str(exc)
            if "already friends" in message:
                raise V1Error(409, "ALREADY_FRIENDS") from exc
            if "request pending" in message:
                raise V1Error(409, "REQUEST_PENDING") from exc
            raise V1Error(400, "INVALID_REQUEST") from exc

    @app.post("/v1/friend-requests/{frm}/approve")
    def v1_friend_approve(frm: str, authorization: str | None = Header(default=None)):
        """仅被申请方可同意；同意后成为双向好友。"""
        p = _bearer(authorization)
        if not friends.has_pending(frm, p["name"]):
            raise V1Error(404, "NOT_FOUND")
        return friends.approve(frm, p["name"])

    @app.post("/v1/friend-requests/{frm}/decline")
    def v1_friend_decline(frm: str, authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        if not friends.has_pending(frm, p["name"]):
            raise V1Error(404, "NOT_FOUND")
        friends.decline(frm, p["name"])
        return {"ok": True}

    @app.put("/v1/friends/{name}/remark")
    def v1_set_friend_remark(name: str, body: V1RemarkIn,
                             authorization: str | None = Header(default=None)):
        """QQ 备注名：按查看者各记各的；空串=清除。非好友 404，给自己备注 400。"""
        p = _bearer(authorization)
        if name == p["name"]:
            raise V1Error(400, "CANNOT_REMARK_SELF")
        if not friends.are_friends(p["name"], name):
            raise V1Error(404, "NOT_FOUND")
        remark = friends.set_remark(p["name"], name, body.remark.strip())
        return {"name": name, "remark": remark}

    @app.delete("/v1/friends/{name}")
    def v1_remove_friend(name: str, authorization: str | None = Header(default=None)):
        """解除好友：无向边双向同时解除，备注与挂起请求一并清理；历史消息不删。"""
        p = _bearer(authorization)
        if not friends.remove_edge(p["name"], name):
            raise V1Error(404, "NOT_FOUND")
        return {"ok": True}

    @app.post("/v1/friends/{name}/conversation")
    def v1_open_friend_conversation(name: str,
                                    authorization: str | None = Header(default=None)):
        """好友↔好友私聊（须先加好友）；按无序对幂等，双方互见对方名字。"""
        p = _bearer(authorization)
        if not friends.are_friends(p["name"], name):
            raise V1Error(403, "NOT_FRIENDS")
        group = groups.create_human_direct_group(p["name"], name)
        gid = group["group_id"]
        for human in group["direct_humans"]:
            if human not in {m["name"] for m in groups.members(gid)}:
                groups.add_member(gid, kind="human", name=human)
        return _conversation(gid, p["name"])

    # ---- 消息：游标分页 + clientMessageId 幂等 ----
    def _require_group(gid: str) -> None:
        if gid not in groups._groups:
            raise V1Error(404, "NOT_FOUND")

    def _require_member(gid: str, name: str) -> None:
        """成员红线（C10）：非成员不得读/写群，缓存与列表不跨账号泄露。"""
        _require_group(gid)
        group = groups._groups[gid]
        if (group.get("conversation_type") == "direct" and group.get("direct_role_id")
                and not any(member.get("role_id") == group.get("direct_role_id")
                            for member in groups.members(gid))):
            raise V1Error(403, "FORBIDDEN")
        if name not in {m["name"] for m in groups.members(gid)}:
            raise V1Error(403, "FORBIDDEN")

    def _task_view(task_id: str, group_id: str) -> dict:
        try:
            task = tasks.get_task(task_id)
        except KeyError:
            raise V1Error(404, "NOT_FOUND") from None
        if task.get("group_id") != group_id:
            raise V1Error(404, "NOT_FOUND")
        return {**task, "group_name": groups._groups[group_id].get("name", group_id)}

    # ---- group members, tasks and approvals: group-scoped authenticated projections ----
    @app.get("/v1/conversations/{gid}/members")
    def v1_members(gid: str, authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _require_member(gid, p["name"])
        out = []
        for member in groups.members(gid):
            role = agent_roles.get(member.get("role_id", "")) if agent_roles and member.get("role_id") else None
            out.append({"member_id": member["member_id"], "name": member["name"],
                        "kind": member["kind"], "status": member.get("status", "unknown"),
                        "qq_number": numbers.assign("member", member.get("role_id") or member["name"]),
                        "duty": role["duty"] if role else member.get("task", ""),
                        "capabilities": role["capabilities"] if role else member.get("capabilities", []),
                        "role_id": member.get("role_id"),
                        "persona": role["persona"] if role else member.get("persona", ""),
                        "skills": role["skills"] if role else member.get("skills", [])})
        return out

    def _require_role_management() -> None:
        if not local_agent_roles or agent_roles is None or memories is None:
            raise V1Error(403, "FEATURE_DISABLED")

    def _owned_role(role_id: str, owner: str) -> dict:
        _require_role_management()
        role = agent_roles.get_for(owner, role_id)
        if role is None:
            raise V1Error(404, "NOT_FOUND")
        return role

    @app.get("/v1/agent-roles")
    def v1_agent_roles(authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _require_role_management()
        return [dict(role, qq_number=numbers.assign("member", role["role_id"]))
                for role in agent_roles.list_for(p["name"])]

    direct_lock = RLock()

    @app.post("/v1/agent-roles/{role_id}/conversation")
    def v1_open_agent_conversation(role_id: str,
                                   authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        role = _owned_role(role_id, p["name"])
        with direct_lock:
            group = groups.create_direct_group(p["name"], role)
            gid = group["group_id"]
            if not any(m["kind"] == "human" and m["name"] == p["name"]
                       for m in groups.members(gid)):
                groups.add_member(gid, kind="human", name=p["name"])
            if not any(m.get("role_id") == role_id for m in groups.members(gid)):
                groups.add_member(gid, kind="agent", name=role["name"],
                                  capabilities=role["capabilities"], role_id=role_id,
                                  persona=role["persona"], task=role["duty"])
            return _conversation(gid, p["name"])

    @app.post("/v1/agent-roles")
    def v1_create_agent_role(body: V1AgentRoleIn,
                             authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _require_role_management()
        try:
            return agent_roles.create(p["name"], body.name, persona=body.persona, duty=body.duty,
                                      capabilities=body.capabilities,
                                      skills=[skill.model_dump() for skill in body.skills])
        except ValueError as error:
            code = "ROLE_NAME_EXISTS" if "already exists" in str(error) else "INVALID_ROLE"
            raise V1Error(409 if code == "ROLE_NAME_EXISTS" else 400, code) from None

    @app.put("/v1/agent-roles/{role_id}")
    def v1_update_agent_role(role_id: str, body: V1AgentRolePatch,
                             authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _owned_role(role_id, p["name"])
        patch = body.model_dump(exclude_unset=True)
        if "skills" in patch and patch["skills"] is not None:
            patch["skills"] = [skill.model_dump() for skill in body.skills or []]
        try:
            updated = agent_roles.update(p["name"], role_id, patch)
        except ValueError as error:
            code = "ROLE_NAME_EXISTS" if "already exists" in str(error) else "INVALID_ROLE"
            raise V1Error(409 if code == "ROLE_NAME_EXISTS" else 400, code) from None
        for gid in list(groups._members):
            for member in groups.members(gid):
                if member.get("role_id") == role_id:
                    groups.bind_role(gid, member["member_id"], updated)
            group = groups._groups.get(gid, {})
            if (group.get("conversation_type") == "direct"
                    and group.get("direct_owner") == p["name"]
                    and group.get("direct_role_id") == role_id):
                groups.update_settings(gid, name=f"与{updated['name']}的私聊")
        return updated

    @app.delete("/v1/agent-roles/{role_id}")
    def v1_delete_agent_role(role_id: str, authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _owned_role(role_id, p["name"])
        direct_groups = []
        for group_id in list(groups._members):
            group = groups._groups.get(group_id, {})
            matching = [member for member in groups.members(group_id)
                        if member.get("role_id") == role_id]
            if not matching:
                continue
            if (group.get("conversation_type") == "direct"
                    and group.get("direct_owner") == p["name"]
                    and group.get("direct_role_id") == role_id):
                direct_groups.extend((group_id, member["member_id"]) for member in matching)
            else:
                raise V1Error(409, "ROLE_IN_GROUP")
        for group_id, member_id in direct_groups:
            groups.remove_member(group_id, member_id)
        if not agent_roles.delete(p["name"], role_id):
            raise V1Error(404, "NOT_FOUND")
        return {"ok": True}

    @app.get("/v1/agent-roles/{role_id}/memories")
    def v1_agent_memories(role_id: str, q: str = "", authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _owned_role(role_id, p["name"])
        return memories.recall(f"agent-role:{role_id}", role_id, q[:1000], limit=50)

    @app.post("/v1/agent-roles/{role_id}/memories")
    def v1_remember_for_agent(role_id: str, body: V1AgentRoleMemoryIn,
                              authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _owned_role(role_id, p["name"])
        if not body.text.strip():
            raise V1Error(400, "EMPTY_MEMORY")
        return memories.remember(f"agent-role:{role_id}", role_id, body.text.strip())

    @app.delete("/v1/agent-roles/{role_id}/memories/{memory_id}")
    def v1_forget_agent(role_id: str, memory_id: str,
                        authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _owned_role(role_id, p["name"])
        if not memories.forget(f"agent-role:{role_id}", role_id, memory_id):
            raise V1Error(404, "NOT_FOUND")
        return {"forgotten": True}

    @app.post("/v1/conversations")
    def v1_create_conversation(body: V1GroupCreateIn,
                               authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _require_role_management()
        if body.mode not in MODES:
            raise V1Error(400, "INVALID_GROUP_MODE")
        if len(set(body.role_ids)) != len(body.role_ids):
            raise V1Error(400, "DUPLICATE_ROLE")
        roles = []
        for role_id in body.role_ids:
            roles.append(_owned_role(role_id, p["name"]))
        group = groups.create_group(body.name.strip(), body.mode)
        gid = group["group_id"]
        groups.add_member(gid, kind="human", name=p["name"])
        for role in roles:
            groups.add_member(gid, kind="agent", name=role["name"],
                              capabilities=role["capabilities"], role_id=role["role_id"],
                              persona=role["persona"], task=role["duty"])
        return _conversation(gid, p["name"])

    @app.post("/v1/conversations/{gid}/members")
    def v1_add_agent_to_conversation(gid: str, body: V1GroupMemberIn,
                                     authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _require_member(gid, p["name"])
        if groups._groups[gid].get("conversation_type") == "direct":
            raise V1Error(409, "DIRECT_CONVERSATION")
        role = _owned_role(body.role_id, p["name"])
        if any(member.get("role_id") == role["role_id"] for member in groups.members(gid)):
            raise V1Error(409, "MEMBER_EXISTS")
        member = groups.add_member(gid, kind="agent", name=role["name"],
                                   capabilities=role["capabilities"], role_id=role["role_id"],
                                   persona=role["persona"], task=role["duty"])
        return {"member_id": member["member_id"], "name": member["name"], "kind": member["kind"],
                "status": member["status"], "duty": member["task"],
                "capabilities": member["capabilities"], "role_id": member["role_id"],
                "persona": member["persona"], "skills": role["skills"]}

    @app.delete("/v1/conversations/{gid}/members/{member_id}")
    def v1_remove_conversation_member(gid: str, member_id: str,
                                      authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _require_member(gid, p["name"])
        member = next((item for item in groups.members(gid) if item["member_id"] == member_id), None)
        if member is None:
            raise V1Error(404, "NOT_FOUND")
        humans = [item for item in groups.members(gid) if item["kind"] == "human"]
        if member["kind"] == "human" and len(humans) <= 1:
            raise V1Error(409, "LAST_HUMAN")
        if not groups.remove_member(gid, member_id):
            raise V1Error(404, "NOT_FOUND")
        return {"ok": True}

    @app.get("/v1/tasks")
    def v1_tasks(authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        out = []
        for gid in groups._groups:
            if not _is_member(gid, p["name"]):
                continue
            out.extend(_task_view(t["task_id"], gid) for t in tasks.group_tasks(gid))
        return out

    @app.get("/v1/conversations/{gid}/tasks")
    def v1_group_tasks(gid: str, authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _require_member(gid, p["name"])
        return [_task_view(t["task_id"], gid) for t in tasks.group_tasks(gid)]

    @app.post("/v1/tasks")
    def v1_create_task(body: V1TaskCreateIn, background: BackgroundTasks,
                       authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        if not local_task_execution:
            raise V1Error(403, "TASK_INTAKE_DISABLED")
        _require_member(body.group_id, p["name"])
        if groups._groups[body.group_id].get("conversation_type") == "direct":
            raise V1Error(409, "DIRECT_CONVERSATION")
        title = body.title.strip()
        brief = body.brief.strip()
        if not title or not brief:
            raise V1Error(400, "EMPTY_TASK")
        assignee = body.assignee.strip()
        collaborative = group_reply is not None and groups._groups[body.group_id]["mode"] == "collaborative"
        if collaborative and len(brief.encode("utf-8")) > 20000:
            raise V1Error(400, "COLLABORATION_BRIEF_TOO_LONG")
        member = next((m for m in groups.members(body.group_id) if m["name"] == assignee), None)
        if member is None or member.get("kind") != "agent":
            raise V1Error(400, "ASSIGNEE_NOT_AGENT")
        key = f"v1:task:{body.group_id}:{p['name']}:{body.client_task_id}"
        payload = {"group_id": body.group_id, "task_id": "", "origin_message_id": None,
                   "assignee": assignee, "title": title, "status": "queued", "brief": brief}
        previous = store.find_by_idempotency_key(key)
        if previous is not None:
            expected = {k: v for k, v in payload.items() if k != "task_id"}
            actual = {k: v for k, v in previous["payload"].items() if k != "task_id"}
            if previous["kind"] != "task.created" or actual != expected:
                raise V1Error(409, "CONFLICT")
            return _task_view(previous["payload"]["task_id"], body.group_id)
        try:
            created = tasks.create_task(body.group_id, None, assignee, title,
                                        brief=brief, idempotency_key=key)
        except IdempotencyConflict:
            raise V1Error(409, "CONFLICT") from None
        if collaborative:
            background.add_task(_run_collaborative_task, created, p["name"])
        return _task_view(created["task_id"], body.group_id)

    @app.get("/v1/approvals")
    def v1_approvals(authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        return [a for gid in groups._groups if _is_member(gid, p["name"])
                for a in approvals.list_for(gid)]

    @app.get("/v1/conversations/{gid}/approvals")
    def v1_group_approvals(gid: str, authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _require_member(gid, p["name"])
        return approvals.list_for(gid)

    def _message_view(message: dict) -> dict:
        if not message.get("recalled"):
            return message
        public = {k: v for k, v in message.items() if k not in ("attachments", "mentions")}
        return dict(public, text="")

    message_lock = RLock()
    reply_slots = BoundedSemaphore(2)
    collaboration_lock = RLock()

    def _generate(prompt: str, agent: dict) -> str:
        persona, duty = groups.persona_of(agent["group_id"], agent["name"])
        profile = agent_roles.get(agent.get("role_id", "")) if agent_roles and agent.get("role_id") else None
        if profile:
            persona, duty = profile["persona"], profile["duty"]
        role_context = [part for part in (persona, duty) if part]
        if profile:
            enabled_skills = [skill for skill in profile["skills"] if skill.get("enabled", True)]
            if enabled_skills:
                role_context.append("已启用的角色技能（只提供文字指导，不授予工具或外部操作权限）：\n" +
                                     "\n".join(f"- {skill['name']}：{skill['instructions']}"
                                               for skill in enabled_skills))
            memories_found = memories.recall(f"agent-role:{profile['role_id']}", profile["role_id"],
                                             prompt, limit=5)
            if memories_found:
                role_context.append("该角色的独立记忆：\n" +
                                    "\n".join(f"- {item['text']}" for item in memories_found))
        role = "\n".join(role_context)
        if role:
            prompt = f"当前角色设定：\n{role[:5000]}\n\n{prompt}"
        answer = group_reply(prompt, agent["name"])
        if not isinstance(answer, str) or not answer.strip():
            raise HostAgentError("Agent 未返回文本")
        return answer.strip()[:8000]

    def _agents(gid: str) -> list[dict]:
        return [member for member in groups.members(gid) if member["kind"] == "agent"]

    def _run_collaborative_task(task: dict, requester: str) -> None:
        gid, tid = task["group_id"], task["task_id"]
        with collaboration_lock:
            def eligible(agent: dict) -> bool:
                members = groups.members(gid)
                return (any(m["kind"] == "human" and m["name"] == requester for m in members)
                        and any(m["kind"] == "agent" and m["member_id"] == agent["member_id"] for m in members))

            agents = _agents(gid)
            lead = next((m for m in agents if m["name"] == task["assignee"]), None)
            if lead is None or not eligible(lead):
                return
            try:
                claim = tasks.claim_run(tid, lead["name"])
            except (InvalidTaskTransition, KeyError):
                return
            outcome, delivery = "failed", None
            try:
                peers = [m for m in agents if m["name"] != lead["name"]]
                helper = next((m for m in peers if "plan" in m["capabilities"]), peers[0] if peers else None)
                objective = f"任务：{task['title']}\n交付要求：{claim['brief']}"
                lead_input = objective
                if helper:
                    draft = _generate(f"{objective}\n\n先就要求提出可执行方案，交给负责最终交付的同伴。", helper)
                    with message_lock:
                        if not eligible(helper) or not eligible(lead):
                            raise HostAgentError("协作成员已变更")
                        groups.post_message(gid, helper["name"], f"「{task['title']}」协作建议\n{draft}",
                                            idempotency_key=f"collaboration:{tid}:draft")
                    lead_input += f"\n\n同伴 {helper['name']} 的建议：\n{draft[:2000]}"
                delivery = _generate(f"{lead_input}\n\n整合建议，直接给出符合交付要求的最终成果。", lead)
                if not eligible(lead):
                    raise HostAgentError("协作成员已变更")
                outcome = "completed"
            except (HostAgentError, ModelRouteError, OSError, ValueError):
                delivery = None
            tasks.finish_claimed_run(claim["run_id"], claim["claim_token"], outcome, delivery)
            if outcome == "completed":
                with message_lock:
                    groups.post_message(gid, lead["name"], f"「{task['title']}」已提交交付，等待验收。\n{delivery}",
                                        idempotency_key=f"collaboration:{tid}:delivery")

    def _record_reply_state(message: dict, agent: str, state: str, *, terminal: bool) -> None:
        message_id = message["message_id"]
        stage = "result" if terminal else "pending"
        store.append("chat.reply.changed", {
            "group_id": message["group_id"], "message_id": message_id, "agent": agent, "state": state,
        }, idempotency_key=f"chat-reply:{message_id}:{stage}")

    def _reply_state(message_id: str) -> dict | None:
        event = (store.find_by_idempotency_key(f"chat-reply:{message_id}:result")
                 or store.find_by_idempotency_key(f"chat-reply:{message_id}:pending"))
        if event:
            return {k: event["payload"][k] for k in ("agent", "state")}
        return None

    def _run_reply(message: dict, agents: list[dict], display: str) -> None:
        gid, mid = message["group_id"], message["message_id"]

        def still_eligible(agent: dict) -> bool:
            current = groups.get_message(mid)
            members = groups.members(gid)
            return bool(current and not current.get("recalled")
                        and any(m["member_id"] == agent["member_id"] for m in members)
                        and any(m["kind"] == "human" and m["name"] == message["sender"] for m in members))

        state = "failed"
        try:
            with message_lock:
                quoted = groups.get_message(message["reply_to"]) if message.get("reply_to") else None
                prompt = message["text"]
                if quoted and quoted["group_id"] == gid and not quoted.get("recalled"):
                    prompt = f"引用消息：{quoted['text'][:2000]}\n\n当前提问：{prompt}"
                elif len(agents) > 1:
                    recent = [m for m in groups.messages(gid)
                              if m.get("group_seq", 0) < message["group_seq"] and not m.get("recalled")][-4:]
                    if recent and len(prompt.encode("utf-8")) < 16000:
                        context = "\n".join(f"{m['sender']}：{m['text'][:320]}" for m in recent)
                        prompt = f"群内讨论背景：\n{context}\n\n当前提问：{prompt}"
            prior = None
            for agent in agents:
                with message_lock:
                    if not still_eligible(agent):
                        state = "canceled"
                        return
                agent_prompt = prompt
                if prior:
                    agent_prompt += f"\n\n同伴 {prior[0]} 的发言：\n{prior[1][:2000]}\n请补充、核对或指出分歧。"
                answer = _generate(agent_prompt, agent)
                with message_lock:
                    if not still_eligible(agent):
                        state = "canceled"
                        return
                    groups.post_message(gid, sender=agent["name"], text=answer,
                                        reply_to=mid, idempotency_key=f"chat-reply:{mid}:{agent['member_id']}")
                prior = (agent["name"], answer)
            state = "answered"
        except (HostAgentError, ModelRouteError, OSError, ValueError):
            return
        finally:
            _record_reply_state(message, display, state, terminal=True)

    def _process_one_reply_job() -> bool:
        if jobs is None or not reply_slots.acquire(blocking=False):
            return False
        job = None
        worker = f"group-reply-{get_ident()}"
        try:
            job = jobs.claim(worker, lease_seconds=120, kind="chat.group_reply")
            if job is None:
                return False
            payload = job["payload"]
            gid, mid = payload["group_id"], payload["message_id"]
            display = payload["display"]
            message = groups.get_message(mid)
            agent_ids = set(payload["agent_member_ids"])
            agents = [member for member in groups.members(gid) if member["member_id"] in agent_ids]
            if message is None or message.get("recalled") or not agents:
                _record_reply_state({"group_id": gid, "message_id": mid}, display,
                                    "canceled", terminal=True)
            else:
                _run_reply(message, agents, display)
            result = _reply_state(mid) or {"agent": display, "state": "failed"}
            jobs.complete(job["job_id"], worker, job["fencing_token"], result=result)
            return True
        except Exception:
            if job is not None:
                try:
                    failed = jobs.fail(job["job_id"], worker, job["fencing_token"],
                                       "group reply worker error")
                    if failed["status"] == "dead":
                        payload = job["payload"]
                        _record_reply_state({"group_id": payload["group_id"],
                                             "message_id": payload["message_id"]},
                                            payload["display"], "failed", terminal=True)
                except Exception:
                    pass
            return True
        finally:
            reply_slots.release()

    def _process_reply_jobs_until(job_id: str) -> None:
        for _ in range(32):
            try:
                if jobs.get(job_id)["status"] in ("done", "dead"):
                    return
            except Exception:
                return
            if not _process_one_reply_job():
                return

    async def _reply_worker_loop(stop_event) -> None:
        while not stop_event.is_set():
            processed = await asyncio.to_thread(_process_one_reply_job)
            if not processed:
                await asyncio.sleep(0.5)

    if jobs is not None:
        app.state.reply_worker_loop = _reply_worker_loop

    def _schedule_reply(message: dict, background: BackgroundTasks) -> dict | None:
        if group_reply is None:
            return None
        members = groups.members(message["group_id"])
        if any(m["kind"] == "agent" and m["name"] == message["sender"] for m in members):
            return None
        mentioned = message["mentions"]["agents"]
        mode = groups._groups[message["group_id"]]["mode"]
        agents = _agents(message["group_id"])
        if mentioned:
            speakers = [m for m in agents if m["member_id"] in mentioned][:1]
        elif mode in ("free_discussion", "collaborative"):
            speakers = agents[:2]
        else:
            speakers = []
        if not speakers:
            return None
        display = "、".join(m["name"] for m in speakers)
        if jobs is not None:
            try:
                job = jobs.enqueue("chat.group_reply", {
                    "group_id": message["group_id"],
                    "message_id": message["message_id"],
                    "agent_member_ids": [member["member_id"] for member in speakers],
                    "display": display,
                }, idempotency_key=f"chat-reply-job:{message['message_id']}")
            except Exception:
                _record_reply_state(message, display, "failed", terminal=True)
                return {"agent": display, "state": "failed"}
            _record_reply_state(message, display, "pending", terminal=False)
            background.add_task(_process_reply_jobs_until, job["job_id"])
            return {"agent": display, "state": "pending"}
        if not reply_slots.acquire(blocking=False):
            _record_reply_state(message, display, "busy", terminal=True)
            return {"agent": display, "state": "busy"}
        try:
            _record_reply_state(message, display, "pending", terminal=False)
            background.add_task(_run_reply_and_release, message, speakers, display)
        except BaseException:
            reply_slots.release()
            raise
        return {"agent": display, "state": "pending"}

    def _run_reply_and_release(message: dict, speakers: list[dict], display: str) -> None:
        try:
            _run_reply(message, speakers, display)
        finally:
            reply_slots.release()

    @app.get("/v1/conversations/{gid}/messages")
    def v1_messages(gid: str, cursor: int = 0, limit: int = 50, q: str = "",
                    authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _require_member(gid, p["name"])
        limit = max(1, min(limit, 200))
        query = q.strip()
        source = groups.messages(gid, q=query) if query else groups.messages(gid)
        pending = [m for m in source if m["group_seq"] > cursor]
        rows = pending[:limit]
        return {"items": [_message_view(m) for m in rows],
                "next_cursor": rows[-1]["group_seq"] if rows else None,
                "has_more": len(pending) > limit}

    @app.post("/v1/conversations/{gid}/messages")
    def v1_post_message(gid: str, body: V1MessageIn, background: BackgroundTasks,
                        authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _require_member(gid, p["name"])
        with message_lock:
            return _submit_message(gid, body, p["name"], background)

    def _submit_message(gid: str, body: V1MessageIn, sender: str, background: BackgroundTasks):
        if not body.text.strip():
            raise V1Error(400, "EMPTY_TEXT")
        if body.client_message_id:
            key = f"v1:cmid:{gid}:{body.client_message_id}"
            existing = groups._find_by_key(key)
            if existing is not None:
                if (existing["sender"] != sender or existing["text"] != body.text
                        or existing.get("reply_to") != body.reply_to):
                    raise V1Error(409, "CONFLICT")  # 同幂等键不同载荷：不得误复用回执
                current = groups.get_message(existing["message_id"]) or existing
                result = dict(_message_view(current), status="committed")
                state = _reply_state(existing["message_id"]) if group_reply is not None else None
                if state:
                    result["agent_reply"] = state
                return result
        else:
            key = None
        if body.reply_to is not None:
            quoted = groups.get_message(body.reply_to)
            if quoted is None or quoted["group_id"] != gid or quoted.get("recalled"):
                raise V1Error(400, "INVALID_REPLY_TO")
        msg = groups.post_message(gid, sender=sender, text=body.text,
                                  reply_to=body.reply_to, idempotency_key=key)
        result = dict(msg, status="committed")
        state = _schedule_reply(msg, background)
        if state:
            result["agent_reply"] = state
        return result

    @app.post("/v1/conversations/{gid}/messages/{mid}/recall")
    def v1_recall_message(gid: str, mid: str, authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _require_member(gid, p["name"])
        with message_lock:
            result = groups.recall_message(gid, mid, p["name"])
        if result == "not_found":
            raise V1Error(404, "NOT_FOUND")
        if result == "forbidden":
            raise V1Error(403, "FORBIDDEN")
        return {"ok": True}

    # ---- 事件：信封 / REST 快照 / WS 续传 ----
    def _envelope(e: dict, gid: str) -> dict:
        payload = e["payload"]
        if e["kind"] == "message.created":
            current = groups.get_message(payload["message_id"])
            if current and current.get("recalled"):
                payload = _message_view(dict(payload, recalled=True))
        elif e["kind"] == "run.started":
            payload = {k: v for k, v in payload.items() if k != "claim_digest"}
        return {"protocolVersion": PROTOCOL_VERSION, "streamId": gid, "eventId": e["event_id"],
                "seq": str(e["seq"]), "conversationId": gid, "occurredAt": str(e["ts"]),
                "payload": {"kind": "haneka-domain",
                            "event": {"kind": e["kind"], "payload": payload}}}

    @app.get("/v1/conversations/{gid}/events")
    def v1_events(gid: str, since: int = 0, limit: int = 100, authorization: str | None = Header(default=None)):
        p = _bearer(authorization)
        _require_member(gid, p["name"])
        limit = max(1, min(limit, 500))
        allrows = store.since(since, group_id=gid)
        return {"items": [_envelope(e, gid) for e in allrows[:limit]],
                "high_water": store.high_water(), "truncated": len(allrows) > limit}

    @app.websocket("/v1/ws/{gid}")
    async def v1_ws(websocket: WebSocket, gid: str, token: str = "", last_seq: int = 0):
        await websocket.accept()
        try:
            principal = _bearer("Bearer " + token if token else None)
        except V1Error:
            await websocket.send_json({"type": "error", "error": "AUTH_REQUIRED"})
            await websocket.close(code=4401)
            return
        if gid not in groups._groups:
            await websocket.send_json({"type": "error", "error": "NOT_FOUND"})
            await websocket.close(code=4404)
            return
        if principal["name"] not in {m["name"] for m in groups.members(gid)}:
            await websocket.send_json({"type": "error", "error": "FORBIDDEN"})
            await websocket.close(code=4403)
            return
        await websocket.send_json({"type": "hello", "protocol_version": PROTOCOL_VERSION,
                                   "stream_id": gid, "high_water": store.high_water()})
        cursor = last_seq
        try:
            while True:
                for e in store.since(cursor, group_id=gid):
                    await websocket.send_json(_envelope(e, gid))
                    cursor = e["seq"]
                try:
                    frame = await asyncio.wait_for(websocket.receive(), timeout=0.05)
                    if frame["type"] == "websocket.disconnect":
                        return
                except TimeoutError:
                    pass
        except WebSocketDisconnect:
            return
