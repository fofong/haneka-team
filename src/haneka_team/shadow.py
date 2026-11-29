"""P0 影子运行骨架（v2 R10 / ADR-SF-001 影子优先）。

四类影子：Shadow-Event（消息/事件/重放/断线）、Shadow-Execution（执行/交接/故障恢复）、
Shadow-Ledger（账本/结算/对账）、Shadow-Evolution（种子/晋升/行为变化）。

五条发布不变量（本模块以代码强制，违反即 ShadowViolation）：
1 影子不污染生产库 —— 影子会话的 DB 路径必须位于影子根目录内；
2 影子 Agent 无真实外部副作用 —— 外部副作用一律经 SideEffectGateway，影子模式只记不执行；
3 影子 Credits 不改生产余额 —— 同不变量 1 的守卫覆盖账本路径；
4 影子种子不得直接晋升 —— PromotionGate 按来源拒绝；
5 影子系统无权修改自身晋升标准 —— 晋升标准写入方为影子时一律拒绝。
"""
from __future__ import annotations

import os
import sqlite3
import time

SHADOW_TYPES = ("event", "execution", "ledger", "evolution")

INVARIANTS = {
    1: "影子不污染生产库",
    2: "影子 Agent 无真实外部副作用",
    3: "影子 Credits 不改生产余额",
    4: "影子种子不得直接晋升",
    5: "影子系统无权修改自身晋升标准",
}


class ShadowViolation(Exception):
    """影子发布不变量违例（任何一条命中都必须终止影子会话并留痕）。"""


class ShadowRuntime:
    """影子会话根：所有路径/副作用都必须经它守卫（SF-2 状态隔离 + SF-3 副作用隔离）。"""

    def __init__(self, shadow_root: str, shadow_type: str):
        if shadow_type not in SHADOW_TYPES:
            raise ShadowViolation(f"unknown shadow type: {shadow_type} (allowed: {SHADOW_TYPES})")
        self.shadow_type = shadow_type
        self.root = os.path.realpath(shadow_root)
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        self.side_effects = SideEffectGateway(shadow=True)

    def guard_db_path(self, path: str) -> str:
        """不变量 1/3：影子会话只允许打开影子根内的库文件。"""
        real = os.path.realpath(path)
        if real != self.root and not real.startswith(self.root + os.sep):
            raise ShadowViolation(
                f"[不变量1/3] shadow session may not touch path outside shadow root: {path!r}")
        return real

    def open_db(self, path: str) -> sqlite3.Connection:
        real = self.guard_db_path(path)
        conn = sqlite3.connect(real)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn


class SideEffectGateway:
    """不变量 2 / R3⑤：一切外部副作用（网络、写真实系统、发消息）统一过闸。"""

    def __init__(self, shadow: bool):
        self.shadow = shadow
        self.blocked_log: list[dict] = []
        self.executed_log: list[dict] = []

    def execute(self, kind: str, fn, *args, **kwargs):
        if self.shadow:
            self.blocked_log.append({"ts": time.time(), "kind": kind})
            raise ShadowViolation(f"[不变量2] shadow session blocked external side effect: {kind}")
        result = fn(*args, **kwargs)
        self.executed_log.append({"ts": time.time(), "kind": kind})
        return result


class PromotionGate:
    """不变量 4/5：晋升门独立于影子系统；影子种子只能经独立验证后由生产侧重新登记。"""

    def __init__(self, criteria: dict | None = None):
        self.criteria = dict(criteria or {})
        self._seeds: dict[str, str] = {}
        self._promoted: set[str] = set()

    def register_seed(self, seed_id: str, origin: str) -> None:
        if origin not in ("shadow", "production"):
            raise ShadowViolation(f"unknown seed origin: {origin}")
        self._seeds[seed_id] = origin

    def promote(self, seed_id: str) -> dict:
        origin = self._seeds.get(seed_id)
        if origin is None:
            raise ShadowViolation(f"unknown seed: {seed_id}")
        if origin == "shadow":
            raise ShadowViolation("[不变量4] shadow seed cannot be promoted directly")
        self._promoted.add(seed_id)
        return {"seed_id": seed_id, "status": "promoted"}

    def update_criteria(self, criteria: dict, caller_shadow: bool = False) -> None:
        if caller_shadow:
            raise ShadowViolation("[不变量5] shadow system cannot modify promotion criteria")
        self.criteria.update(criteria)
