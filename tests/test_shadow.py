"""P0 影子运行骨架（v2 R10）：四类影子 + 五条发布不变量反例对（含 R3⑤ 副作用隔离）。"""
import sqlite3

import pytest

from haneka_team.shadow import (
    SHADOW_TYPES, PromotionGate, ShadowRuntime, ShadowViolation, SideEffectGateway,
)


def test_four_shadow_types_registered():
    assert SHADOW_TYPES == ("event", "execution", "ledger", "evolution")


# ---------- 不变量 1：影子不污染生产库 ----------

def test_shadow_db_must_live_under_shadow_root(tmp_path):
    sr = ShadowRuntime(str(tmp_path / "shadow"), "event")
    good = sr.guard_db_path(str(tmp_path / "shadow" / "events.db"))
    assert good.startswith(str(tmp_path / "shadow"))
    with pytest.raises(ShadowViolation):  # 反例：影子会话打开生产库
        sr.guard_db_path(str(tmp_path / "prod" / "events.db"))


def test_shadow_open_db_writes_stay_isolated(tmp_path):
    prod = tmp_path / "prod.db"
    conn = sqlite3.connect(prod)
    conn.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY, kind TEXT)")
    conn.execute("INSERT INTO events (kind) VALUES ('real')")
    conn.commit()
    conn.close()
    sr = ShadowRuntime(str(tmp_path / "shadow"), "event")
    db = sr.open_db(str(tmp_path / "shadow" / "s.db"))
    db.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY, kind TEXT)")
    db.execute("INSERT INTO events (kind) VALUES ('shadow-replay')")
    db.commit()
    prod_rows = sqlite3.connect(prod).execute("SELECT kind FROM events").fetchall()
    assert prod_rows == [("real",)]  # 生产库零变化


# ---------- 不变量 2 / R3⑤：影子 Agent 无真实外部副作用 ----------

def test_side_effect_gateway_blocks_in_shadow():
    calls = []
    gw = SideEffectGateway(shadow=True)
    with pytest.raises(ShadowViolation):  # 反例：影子模式发真实请求/写真实系统
        gw.execute("http_post", lambda: calls.append("sent"))
    assert calls == []
    assert gw.blocked_log  # 拦截必须留痕可审计
    live = SideEffectGateway(shadow=False)
    live.execute("http_post", lambda: calls.append("sent"))
    assert calls == ["sent"]


# ---------- 不变量 3：影子 Credits 不改生产余额 ----------

def test_credit_ops_rejected_on_production_ledger(tmp_path):
    sr = ShadowRuntime(str(tmp_path / "shadow"), "ledger")
    with pytest.raises(ShadowViolation):  # 反例：影子结算写生产账本
        sr.guard_db_path(str(tmp_path / "prod" / "credits.db"))
    shadow_ledger = sr.guard_db_path(str(tmp_path / "shadow" / "credits.db"))
    assert shadow_ledger.startswith(sr.root)


# ---------- 不变量 4/5：影子种子不得直接晋升；影子无权改晋升标准 ----------

def test_shadow_seed_cannot_promote():
    gate = PromotionGate()
    gate.register_seed("s1", origin="shadow")
    gate.register_seed("s2", origin="production")
    with pytest.raises(ShadowViolation):  # 反例：影子种子直接晋升
        gate.promote("s1")
    assert gate.promote("s2")["status"] == "promoted"


def test_shadow_cannot_modify_promotion_criteria():
    gate = PromotionGate(criteria={"min_pass_rate": 0.8})
    with pytest.raises(ShadowViolation):  # 反例：影子系统放宽自己的晋升标准
        gate.update_criteria({"min_pass_rate": 0.0}, caller_shadow=True)
    gate.update_criteria({"min_pass_rate": 0.9}, caller_shadow=False)
    assert gate.criteria["min_pass_rate"] == 0.9


def test_unknown_shadow_type_rejected(tmp_path):
    with pytest.raises(ShadowViolation):
        ShadowRuntime(str(tmp_path / "s"), "magic")
