"""Group / Member / Message / Thread domain over the event store (§5.4)."""
from __future__ import annotations

import time
import uuid

from .events import EventStore


class GroupService:
    def __init__(self, store: EventStore):
        self.store = store
        self._groups: dict[str, dict] = {}
        self._members: dict[str, list[dict]] = {}
        self._messages: dict[str, dict] = {}
        self._group_seq: dict[str, int] = {}
        self._read_marks: dict[tuple[str, str], int] = {}  # (group_id, reader) -> 已读群头水位
        self._member_prefs: dict[tuple[str, str], dict] = {}  # (group_id, member) -> {pinned, muted}
        self._cursor = 0
        self._project_new()

    # ---- Group ----
    def create_group(self, name: str, mode: str = "default_single") -> dict:
        group = {"group_id": uuid.uuid4().hex, "name": name, "mode": mode}
        self.store.append("group.created", group, idempotency_key=f"group-{group['group_id']}")
        self._project_new()
        return group

    def create_direct_group(self, owner: str, role: dict) -> dict:
        role_id = role["role_id"]
        group_id = uuid.uuid5(uuid.NAMESPACE_URL, f"haneka-team:agent-dm:{owner}:{role_id}").hex
        group = {
            "group_id": group_id,
            "name": f"与{role['name']}的私聊",
            "mode": "free_discussion",
            "conversation_type": "direct",
            "direct_owner": owner,
            "direct_role_id": role_id,
        }
        existing = self._groups.get(group_id)
        if existing is not None:
            if existing.get("name") != group["name"]:
                return self.update_settings(group_id, name=group["name"])
            return existing
        event = self.store.append_idempotent(
            "group.created", group, idempotency_key=f"agent-dm:{owner}:{role_id}")
        self._project_new()
        return event["payload"]

    def create_human_direct_group(self, a: str, b: str) -> dict:
        """人类↔人类私聊：按无序对生成稳定群号，幂等（QQ 语义：一人一个私聊窗口）。"""
        pair = sorted([a, b])
        group_id = uuid.uuid5(uuid.NAMESPACE_URL,
                              f"haneka-team:human-dm:{pair[0]}:{pair[1]}").hex
        existing = self._groups.get(group_id)
        if existing is not None:
            return existing
        group = {
            "group_id": group_id,
            "name": f"{a}与{b}的私聊",
            "mode": "free_discussion",
            "conversation_type": "direct",
            "direct_humans": pair,
        }
        self.store.append_idempotent("group.created", group,
                                     idempotency_key=f"human-dm:{group_id}")
        self._project_new()
        return self._groups[group_id]

    def update_settings(self, group_id: str, name: str | None = None, mode: str | None = None) -> dict:
        from .arbitration import MODES
        if mode is not None and mode not in MODES:
            raise ValueError(f"unknown mode {mode}")
        patch = {}
        if name is not None and name.strip():
            patch["name"] = name.strip()
        if mode is not None:
            patch["mode"] = mode
        if patch:
            self.store.append("group.settings_set", {"group_id": group_id, **patch},
                              idempotency_key=f"set-{group_id}-{uuid.uuid4().hex}")
            self._project_new()
        return self._groups[group_id]

    # ---- Member ----
    def add_member(self, group_id: str, kind: str, name: str, capabilities: list[str] | None = None,
                   response_mode: str = "mention_only", keywords: list[str] | None = None,
                   role_id: str | None = None, persona: str = "", task: str = "") -> dict:
        member = {
            "group_id": group_id,
            "member_id": uuid.uuid4().hex,
            "kind": kind,
            "name": name,
            "capabilities": capabilities or [],
            "status": "online",
            "response_mode": response_mode,  # 被动响应三档: mention_only/keyword/full（QQ 群机器人范式）
            "keywords": keywords or [],
        }
        if role_id:
            member.update({"role_id": role_id, "persona": persona, "task": task})
        self.store.append("member.joined", member, idempotency_key=f"member-{member['member_id']}")
        self._project_new()
        # QQ 语义：新成员对入群前的历史消息没有红点，水位直接推到当前群头。
        self.mark_read(group_id, name)
        return member

    def set_response_mode(self, group_id: str, member_id: str, mode: str,
                          keywords: list[str] | None = None) -> dict | None:
        if mode not in ("mention_only", "keyword", "full"):
            return None
        if not any(m["member_id"] == member_id for m in self._members.get(group_id, [])):
            return None
        self.store.append("member.response_mode_set",
                          {"group_id": group_id, "member_id": member_id,
                           "mode": mode, "keywords": keywords or []},
                          idempotency_key=f"rmode-{member_id}-{uuid.uuid4().hex}")
        self._project_new()
        return self.member(member_id)

    def remove_member(self, group_id: str, member_id: str) -> bool:
        if not any(m["member_id"] == member_id for m in self._members.get(group_id, [])):
            return False
        self.store.append("member.left", {"group_id": group_id, "member_id": member_id},
                          idempotency_key=f"left-{member_id}-{uuid.uuid4().hex}")
        self._project_new()
        return True

    def bind_role(self, group_id: str, member_id: str, role: dict) -> dict | None:
        member = next((m for m in self._members.get(group_id, [])
                       if m["member_id"] == member_id and m["kind"] == "agent"), None)
        if member is None:
            return None
        patch = {"group_id": group_id, "member_id": member_id, "role_id": role["role_id"],
                 "name": role["name"], "capabilities": role.get("capabilities", []),
                 "persona": role.get("persona", ""), "task": role.get("duty", "")}
        self.store.append("member.role_bound", patch,
                          idempotency_key=f"member-role-{member_id}-{uuid.uuid4().hex}")
        self._project_new()
        return self.member(member_id)

    # ---- Persona（群成员人格/任务设定）----
    def set_persona(self, group_id: str, member_id: str, persona: str, task: str = "") -> dict | None:
        self.store.append("member.persona_set",
                          {"group_id": group_id, "member_id": member_id,
                           "persona": persona, "task": task},
                          idempotency_key=f"persona-{member_id}-{uuid.uuid4().hex}")
        self._project_new()
        return self.member(member_id)

    def member(self, member_id: str) -> dict | None:
        for ms in self._members.values():
            for m in ms:
                if m["member_id"] == member_id:
                    return m
        return None

    def persona_of(self, group_id: str, name: str) -> tuple[str, str]:
        for m in self._members.get(group_id, []):
            if m["name"] == name:
                return m.get("persona", ""), m.get("task", "")
        return "", ""

    # ---- Announcement（群公告 = 该群长期系统提示，QQ 范式）----
    def set_announcement(self, group_id: str, text: str, set_by: str = "") -> dict:
        ann = {"text": text, "set_by": set_by, "at": time.time()}
        self.store.append("group.announcement_set", {"group_id": group_id, **ann},
                          idempotency_key=f"ann-{group_id}-{uuid.uuid4().hex}")
        self._project_new()
        return self._groups[group_id]["announcement"]

    # ---- Recall / React / Pin（QQ 消息操作三件套）----
    def recall_message(self, group_id: str, message_id: str, by: str, side_effect: str = "none") -> str:
        """撤回红线: 必须声明副作用状态 none/rolled_back/irreversible（撤回≠回滚）。"""
        msg = self._messages.get(message_id)
        if msg is None or msg["group_id"] != group_id:
            return "not_found"
        if msg["sender"] != by:
            return "forbidden"
        if msg.get("recalled"):
            return "already"
        if side_effect not in ("none", "rolled_back", "irreversible"):
            return "bad_side_effect"
        self.store.append("message.recalled",
                          {"group_id": group_id, "message_id": message_id,
                           "by": by, "side_effect": side_effect},
                          idempotency_key=f"recall-{message_id}")
        self._project_new()
        return "ok"

    def react(self, group_id: str, message_id: str, member: str, emoji: str) -> bool:
        msg = self._messages.get(message_id)
        if msg is None or msg["group_id"] != group_id:
            return False
        self.store.append("message.reacted",
                          {"group_id": group_id, "message_id": message_id,
                           "member": member, "emoji": emoji},
                          idempotency_key=f"react-{message_id}-{member}-{emoji}-{uuid.uuid4().hex}")
        self._project_new()
        return True

    def pin_message(self, group_id: str, message_id: str, by: str) -> bool:
        msg = self._messages.get(message_id)
        if msg is None or msg["group_id"] != group_id:
            return False
        self.store.append("message.pinned",
                          {"group_id": group_id, "message_id": message_id, "by": by},
                          idempotency_key=f"pin-{message_id}-{uuid.uuid4().hex}")
        self._project_new()
        return True

    def unpin_message(self, group_id: str, message_id: str) -> bool:
        if message_id not in self._groups.get(group_id, {}).get("pins", []):
            return False
        self.store.append("message.unpinned", {"group_id": group_id, "message_id": message_id},
                          idempotency_key=f"unpin-{message_id}-{uuid.uuid4().hex}")
        self._project_new()
        return True

    def pins(self, group_id: str) -> list[dict]:
        return [self._messages[mid] for mid in self._groups.get(group_id, {}).get("pins", [])
                if mid in self._messages]

    # ---- Message / Thread ----
    def post_message(
        self,
        group_id: str,
        sender: str,
        text: str,
        reply_to: str | None = None,
        idempotency_key: str | None = None,
        raw_at_all: bool = False,
        attachments: list[dict] | None = None,
    ) -> dict:
        key = idempotency_key or f"msg-{uuid.uuid4().hex}"
        existing = self._find_by_key(key)
        if existing is not None:
            return existing
        thread_id = self._messages[reply_to]["thread_id"] if reply_to else uuid.uuid4().hex
        seq = self._group_seq.get(group_id, 0) + 1
        msg = {
            "group_id": group_id,
            "message_id": uuid.uuid4().hex,
            "thread_id": thread_id,
            "reply_to": reply_to,
            "sender": sender,
            "text": text,
            "group_seq": seq,
            "mentions": self._parse_mentions(group_id, text, raw_at_all),
        }
        if attachments:
            msg["attachments"] = attachments
        self.store.append("message.created", msg, idempotency_key=key)
        self._project_new()
        return msg

    def get_message(self, message_id: str) -> dict | None:
        return self._messages.get(message_id)

    def group_message_count(self, group_id: str) -> int:
        return self._group_seq.get(group_id, 0)

    def mark_read(self, group_id: str, reader: str, seq: int | None = None) -> int:
        """把 reader 的已读水位推到 seq（缺省=群头，超过群头钳制到群头；只增不减）。"""
        head = self._group_seq.get(group_id, 0)
        target = head if seq is None else min(max(0, seq), head)
        key = (group_id, reader)
        current = self._read_marks.get(key, 0)
        if target <= current:
            return current
        self.store.append("message.read", {"group_id": group_id, "reader": reader, "seq": target})
        self._project_new()
        return target

    def unread_count(self, group_id: str, name: str) -> int:
        """未读 = 水位之后、非本人发出、且未被撤回的消息条数。"""
        watermark = self._read_marks.get((group_id, name), 0)
        return sum(1 for m in self._messages.values()
                   if m["group_id"] == group_id and m["group_seq"] > watermark
                   and m["sender"] != name and not m.get("recalled"))

    def member_prefs(self, group_id: str, name: str) -> dict:
        prefs = self._member_prefs.get((group_id, name), {})
        return {"pinned": bool(prefs.get("pinned")), "muted": bool(prefs.get("muted"))}

    def set_member_prefs(self, group_id: str, name: str, *, pinned: bool | None = None,
                         muted: bool | None = None) -> dict:
        """per-user 会话偏好（置顶/免打扰）：与当前值相同则不产生事件（幂等防事件膨胀）。"""
        current = self.member_prefs(group_id, name)
        target = {"pinned": current["pinned"] if pinned is None else pinned,
                  "muted": current["muted"] if muted is None else muted}
        if target != current:
            self.store.append("member.pref_set",
                              {"group_id": group_id, "member": name, **target})
            self._project_new()
        return target

    def members(self, group_id: str) -> list[dict]:
        return list(self._members.get(group_id, []))

    def messages(self, group_id: str, q: str | None = None, sender: str | None = None) -> list[dict]:
        out = sorted(
            (m for m in self._messages.values() if m["group_id"] == group_id),
            key=lambda m: m["group_seq"],
        )
        if q:
            out = [m for m in out if q in m["text"]]
        if sender:
            out = [m for m in out if m["sender"] == sender]
        return out

    # ---- internals ----
    def _parse_mentions(self, group_id: str, text: str, raw_at_all: bool) -> dict:
        members = self._members.get(group_id, [])
        humans = [m["name"] for m in members if m["kind"] == "human"]
        agents = [m["member_id"] for m in members if m["kind"] == "agent"]
        if raw_at_all and "@全体" in text:
            return {"humans": humans, "agents": agents}
        hs = list(humans) if "@全体人类" in text else []
        ags = list(agents) if "@全体Agent" in text else []
        for m in members:
            if f"@{m['name']}" in text:
                target = hs if m["kind"] == "human" else ags
                val = m["name"] if m["kind"] == "human" else m["member_id"]
                if val not in target:
                    target.append(val)
        return {"humans": hs, "agents": ags}

    def _find_by_key(self, key: str) -> dict | None:
        row = self.store._db.execute(
            "SELECT payload FROM events WHERE idempotency_key=?", (key,)
        ).fetchone()
        import json

        return json.loads(row[0]) if row else None

    def _project_new(self) -> None:
        events = self.store.since(self._cursor)
        for e in events:
            self._project(e)
        if events:
            self._cursor = events[-1]["seq"]

    def _project(self, e: dict) -> None:
        p = e["payload"]
        if e["kind"] == "group.created":
            self._groups[p["group_id"]] = p
            self._members.setdefault(p["group_id"], [])
        elif e["kind"] == "group.settings_set":
            if p["group_id"] in self._groups:
                for k in ("name", "mode"):
                    if k in p:
                        self._groups[p["group_id"]][k] = p[k]
        elif e["kind"] == "member.left":
            self._members[p["group_id"]] = [m for m in self._members.get(p["group_id"], [])
                                            if m["member_id"] != p["member_id"]]
        elif e["kind"] == "member.joined":
            self._members.setdefault(p["group_id"], []).append(p)
        elif e["kind"] == "member.persona_set":
            for m in self._members.get(p["group_id"], []):
                if m["member_id"] == p["member_id"]:
                    m["persona"] = p["persona"]
                    m["task"] = p["task"]
        elif e["kind"] == "member.role_bound":
            for m in self._members.get(p["group_id"], []):
                if m["member_id"] == p["member_id"]:
                    m.update({key: value for key, value in p.items()
                              if key not in ("group_id", "member_id")})
        elif e["kind"] == "member.response_mode_set":
            for m in self._members.get(p["group_id"], []):
                if m["member_id"] == p["member_id"]:
                    m["response_mode"] = p["mode"]
                    m["keywords"] = p["keywords"]
        elif e["kind"] == "message.recalled":
            if p["message_id"] in self._messages:
                self._messages[p["message_id"]]["recalled"] = True
                self._messages[p["message_id"]]["recalled_by"] = p["by"]
                self._messages[p["message_id"]]["side_effect"] = p["side_effect"]
        elif e["kind"] == "message.reacted":
            msg = self._messages.get(p["message_id"])
            if msg is not None:
                r = msg.setdefault("reactions", {})
                lst = r.setdefault(p["emoji"], [])
                if p["member"] in lst:
                    lst.remove(p["member"])
                else:
                    lst.append(p["member"])
        elif e["kind"] == "message.pinned":
            pins = self._groups.setdefault(p["group_id"], {}).setdefault("pins", [])
            if p["message_id"] not in pins:
                pins.append(p["message_id"])
        elif e["kind"] == "message.unpinned":
            if p["group_id"] in self._groups:
                self._groups[p["group_id"]]["pins"] = [
                    x for x in self._groups[p["group_id"]].get("pins", []) if x != p["message_id"]]
        elif e["kind"] == "group.announcement_set":
            if p["group_id"] in self._groups:
                self._groups[p["group_id"]]["announcement"] = {
                    "text": p["text"], "set_by": p["set_by"], "at": p["at"]}
        elif e["kind"] == "message.created":
            p.setdefault("created_at", e["ts"])  # 事件信封时间回填（历史消息亦可追溯）
            self._messages[p["message_id"]] = p
            self._group_seq[p["group_id"]] = max(self._group_seq.get(p["group_id"], 0), p["group_seq"])
        elif e["kind"] == "message.read":
            key = (p["group_id"], p["reader"])
            self._read_marks[key] = max(self._read_marks.get(key, 0), p["seq"])
        elif e["kind"] == "member.pref_set":
            self._member_prefs[(p["group_id"], p["member"])] = {
                "pinned": bool(p.get("pinned")), "muted": bool(p.get("muted"))}
