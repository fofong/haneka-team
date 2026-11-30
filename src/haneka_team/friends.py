"""服务端好友体系（事件溯源）——QQ 好友 + 双向互加（好友请求/同意）.

边模型：好友=无向边 {a,b}；请求=有向 pending。旧事件 friend.added {name}
投影为 (沣锅, name) 边（本部署唯一人类主账号），向后兼容。
"""
from __future__ import annotations

from .events import EventStore

OWNER = "沣锅"


class FriendService:
    def __init__(self, store: EventStore):
        self.store = store
        self._friends: list[dict] = []      # 主账号视角列表（客户端兼容）
        self._edges: set[frozenset] = set()
        self._requests: list[dict] = []
        self._remarks: dict[tuple[str, str], str] = {}  # (owner, friend) -> 备注名（各记各的）
        self._cursor = 0
        self._project_new()

    def add(self, name: str, kind: str = "human", by: str = OWNER) -> dict:
        if any(f["name"] == name for f in self._friends):
            raise ValueError(f"friend exists: {name}")
        self.store.append("friend.added", {"name": name, "kind": kind, "by": by},
                          idempotency_key=f"friend-{name}")
        self._project_new()
        return {"name": name, "kind": kind}

    def remove(self, name: str) -> bool:
        if not any(f["name"] == name for f in self._friends):
            return False
        self.store.append("friend.removed", {"name": name},
                          idempotency_key=f"friend-rm-{name}")
        self._project_new()
        return True

    def request(self, frm: str, to: str) -> dict:
        if frm == to:
            raise ValueError("cannot add yourself")
        if frozenset((frm, to)) in self._edges:
            raise ValueError("already friends")
        if any(r["from"] == frm and r["to"] == to for r in self._requests):
            raise ValueError("request pending")
        self.store.append("friend.requested", {"from": frm, "to": to},
                          idempotency_key=f"freq-{frm}-{to}")
        self._project_new()
        return {"from": frm, "to": to}

    def approve(self, frm: str, to: str) -> dict:
        if not any(r["from"] == frm and r["to"] == to for r in self._requests):
            raise ValueError("no such request")
        self.store.append("friend.approved", {"from": frm, "to": to},
                          idempotency_key=f"fapp-{frm}-{to}")
        self._project_new()
        return {"from": frm, "to": to}

    def decline(self, frm: str, to: str) -> bool:
        if not any(r["from"] == frm and r["to"] == to for r in self._requests):
            return False
        self.store.append("friend.declined", {"from": frm, "to": to},
                          idempotency_key=f"fdec-{frm}-{to}")
        self._project_new()
        return True

    def are_friends(self, a: str, b: str) -> bool:
        return a != b and frozenset((a, b)) in self._edges

    def list_for(self, name: str) -> list[dict]:
        """任意用户的视角好友列表（无向边投影；好友边只存在于人类之间）。"""
        return [{"name": other, "kind": "human", "remark": self._remarks.get((name, other), "")}
                for edge in sorted(self._edges, key=lambda e: tuple(sorted(e)))
                for other in ([x for x in edge if x != name]) if name in edge]

    def remark_of(self, owner: str, friend: str) -> str:
        return self._remarks.get((owner, friend), "")

    def set_remark(self, owner: str, friend: str, remark: str) -> str:
        """备注名按查看者各记各的（QQ 语义）；空串=清除。"""
        self.store.append("friend.remarked", {"owner": owner, "friend": friend, "remark": remark})
        self._project_new()
        return remark

    def remove_edge(self, a: str, b: str) -> bool:
        """解除好友：无向边双向同时解除，备注与挂起请求一并清理；历史消息不删。"""
        if frozenset((a, b)) not in self._edges:
            return False
        self.store.append("friend.edge_removed", {"a": a, "b": b})
        self._project_new()
        return True

    def incoming_for(self, name: str) -> list[dict]:
        return [dict(r) for r in self._requests if r["to"] == name]

    def outgoing_for(self, name: str) -> list[dict]:
        return [dict(r) for r in self._requests if r["from"] == name]

    def has_pending(self, frm: str, to: str) -> bool:
        return any(r["from"] == frm and r["to"] == to for r in self._requests)

    def list_requests(self) -> list[dict]:
        return list(self._requests)

    def list(self) -> list[dict]:
        return list(self._friends)

    def _project_new(self) -> None:
        events = self.store.since(self._cursor)
        for e in events:
            p = e["payload"]
            if e["kind"] == "friend.added":
                self._friends.append({"name": p["name"], "kind": p.get("kind", "human")})
                self._edges.add(frozenset((p.get("by", OWNER), p["name"])))
            elif e["kind"] == "friend.removed":
                self._friends = [f for f in self._friends if f["name"] != p["name"]]
                self._edges = {ed for ed in self._edges if ed != frozenset((OWNER, p["name"]))}
            elif e["kind"] == "friend.requested":
                self._requests.append({"from": p["from"], "to": p["to"]})
            elif e["kind"] == "friend.approved":
                self._requests = [r for r in self._requests if not (r["from"] == p["from"] and r["to"] == p["to"])]
                self._edges.add(frozenset((p["from"], p["to"])))
                for me, other in ((p["from"], p["to"]), (p["to"], p["from"])):
                    if me == OWNER and not any(f["name"] == other for f in self._friends):
                        self._friends.append({"name": other, "kind": "human"})
            elif e["kind"] == "friend.declined":
                self._requests = [r for r in self._requests if not (r["from"] == p["from"] and r["to"] == p["to"])]
            elif e["kind"] == "friend.remarked":
                key = (p["owner"], p["friend"])
                if p.get("remark"):
                    self._remarks[key] = p["remark"]
                else:
                    self._remarks.pop(key, None)
            elif e["kind"] == "friend.edge_removed":
                self._edges.discard(frozenset((p["a"], p["b"])))
                self._remarks.pop((p["a"], p["b"]), None)
                self._remarks.pop((p["b"], p["a"]), None)
                self._requests = [r for r in self._requests
                                  if {r["from"], r["to"]} != {p["a"], p["b"]}]
        if events:
            self._cursor = events[-1]["seq"]
