"""P0 最小安全基座六项（v2 R3）反例对：
①身份认证与群组访问隔离 ②Agent 角色状态/工作目录/凭证隔离 ③工具前确定性权限检查
④审批凭证防重放（nonce 一次性消费） ⑤影子任务副作用隔离（见 test_shadow.py） ⑥独立紧急停机。"""
import time

import pytest

from haneka_team.secbase import (
    AccessDenied, AuthError, EmergencyStopError, IsolationError,
    GroupAccessGate, IdentityRegistry, KillSwitch, PermissionEngine,
    WorkspaceIsolation, ApprovalCredential,
)


# ---------- ① 身份认证与群组访问隔离 ----------

def test_token_roundtrip_and_audience_binding():
    reg = IdentityRegistry(secret="s" * 32)
    reg.register("alice", kind="human")
    reg.register("bot-a", kind="agent")
    tok = reg.issue_token("alice", aud="team-api", ttl=60)
    assert reg.verify_token(tok, aud="team-api")["name"] == "alice"
    with pytest.raises(AuthError):  # 反例：受众绑定——token 不得跨系统转发
        reg.verify_token(tok, aud="market-api")


def test_expired_and_tampered_token_rejected():
    reg = IdentityRegistry(secret="s" * 32)
    reg.register("alice", kind="human")
    tok = reg.issue_token("alice", aud="team-api", ttl=-1)
    with pytest.raises(AuthError):  # 反例：过期凭证
        reg.verify_token(tok, aud="team-api")
    good = reg.issue_token("alice", aud="team-api", ttl=60)
    head, sig = good.rsplit(".", 1)
    with pytest.raises(AuthError):  # 反例：篡改 payload
        reg.verify_token(head + "x." + sig, aud="team-api")
    other = IdentityRegistry(secret="t" * 32)
    other.register("alice", kind="human")
    with pytest.raises(AuthError):  # 反例：异密钥签发
        other.verify_token(good, aud="team-api")


def test_group_access_isolation():
    reg = IdentityRegistry(secret="s" * 32)
    reg.register("alice", kind="human")
    reg.register("bob", kind="human")
    gate = GroupAccessGate(reg)
    gate.add_member("g1", "alice")
    tok = reg.issue_token("alice", aud="team-api", ttl=60)
    assert gate.assert_member(tok, "g1", aud="team-api")["name"] == "alice"
    with pytest.raises(AccessDenied):  # 反例：非成员访问群
        gate.assert_member(reg.issue_token("bob", aud="team-api", ttl=60), "g1", aud="team-api")
    with pytest.raises(AccessDenied):  # 反例：跨群访问
        gate.assert_member(tok, "g2", aud="team-api")


# ---------- ② Agent 角色状态/工作目录/凭证隔离 ----------

def test_workspace_isolation_blocks_escape(tmp_path):
    iso = WorkspaceIsolation(str(tmp_path / "agents"))
    ws_a = iso.workspace_for("bot-a")
    ws_b = iso.workspace_for("bot-b")
    assert ws_a != ws_b
    ok = iso.resolve_within("bot-a", "workspace/notes.txt")
    assert ok.startswith(ws_a)
    with pytest.raises(IsolationError):  # 反例：路径穿越到他人工作区
        iso.resolve_within("bot-a", "../bot-b/secret.txt")
    with pytest.raises(IsolationError):  # 反例：绝对路径逃逸
        iso.resolve_within("bot-a", "/etc/passwd")


def test_credentials_namespaced_per_agent(tmp_path):
    iso = WorkspaceIsolation(str(tmp_path / "agents"))
    ca = iso.credentials_dir_for("bot-a")
    cb = iso.credentials_dir_for("bot-b")
    assert ca != cb and ca.startswith(iso.root) and cb.startswith(iso.root)
    with pytest.raises(IsolationError):  # 反例：A 不得解析 B 的凭证目录
        iso.resolve_within("bot-a", f"../bot-b/credentials/token")


# ---------- ③ 工具调用前确定性权限检查（R5 语义） ----------

def test_deny_cannot_be_overridden_by_allow():
    eng = PermissionEngine()
    eng.add_rule("deny", "tool:exec_code", layer="user")
    eng.add_rule("allow", "tool:*", layer="user")
    d = eng.evaluate("tool:exec_code", {})
    assert d.effect == "deny" and d.reason == "rule"  # 反例：allow 永不可破 deny


def test_unknown_defaults_to_deny():
    eng = PermissionEngine()
    d = eng.evaluate("tool:unknown_thing", {})
    assert d.effect == "deny" and d.reason == "unknown"  # unknown=默认拒绝


def test_ask_requires_human_approval_not_autoexec():
    eng = PermissionEngine()
    eng.add_rule("ask", "file:write_prod", layer="user")
    d = eng.evaluate("file:write_prod", {})
    assert d.effect == "ask"  # ask=发起人工审批，不得直接执行


def test_managed_layer_cannot_be_overridden_or_removed():
    eng = PermissionEngine()
    eng.add_rule("deny", "system:*", layer="managed")
    with pytest.raises(AuthError):  # 反例：下层不得移除 managed 规则
        eng.remove_rule("deny", "system:*", layer="user")
    eng.add_rule("allow", "system:config", layer="user")
    assert eng.evaluate("system:config", {}).effect == "deny"  # managed 不可覆盖


def test_deny_rule_change_requires_policy_change_flow():
    eng = PermissionEngine(policy_change_token="correct-token")
    eng.add_rule("deny", "tool:exec_code", layer="user")
    with pytest.raises(AuthError):  # 反例：普通流程不得改 deny
        eng.remove_rule("deny", "tool:exec_code", layer="user")
    eng.remove_rule("deny", "tool:exec_code", layer="user", policy_change_token="correct-token")
    assert eng.evaluate("tool:exec_code", {}).effect == "deny"  # 移除后 unknown 仍默认拒


# ---------- ④ 审批凭证防重放（nonce 一次性消费） ----------

def test_approval_credential_one_time_and_bindings():
    cred = ApprovalCredential(secret="c" * 32)
    ticket = cred.issue(approval_id="a1", holder="bot-a", aud="worker", action_hash="h1", ttl=60)
    assert cred.redeem(ticket, holder="bot-a", aud="worker")["approval_id"] == "a1"
    with pytest.raises(AuthError):  # 反例：重放
        cred.redeem(ticket, holder="bot-a", aud="worker")
    t2 = cred.issue(approval_id="a2", holder="bot-a", aud="worker", action_hash="h2", ttl=60)
    with pytest.raises(AuthError):  # 反例：他人冒用
        cred.redeem(t2, holder="bot-b", aud="worker")
    t3 = cred.issue(approval_id="a3", holder="bot-a", aud="worker", action_hash="h3", ttl=-1)
    with pytest.raises(AuthError):  # 反例：过期凭证
        cred.redeem(t3, holder="bot-a", aud="worker")


# ---------- ⑥ 独立于 Team 的紧急停机 ----------

def test_killswitch_blocks_worker_even_if_team_healthy(tmp_path):
    ks = KillSwitch(str(tmp_path / "killswitch.json"), control_token="tok")
    ks.guard("bot-a")  # 未停机时放行（Team 健康场景）
    ks.engage(actor="luca", token="tok", scope="global", reason="incident")
    with pytest.raises(EmergencyStopError):  # 反例：Team 一切正常也必须停
        ks.guard("bot-a")
    with pytest.raises(EmergencyStopError):
        ks.guard("bot-b")
    ks.disengage(actor="luca", token="tok", scope="global")
    ks.guard("bot-a")


def test_killswitch_agent_scope_and_token(tmp_path):
    ks = KillSwitch(str(tmp_path / "ks2.json"), control_token="tok")
    with pytest.raises(AuthError):  # 反例：错误 token 不得停机
        ks.engage(actor="x", token="wrong", scope="global")
    ks.engage(actor="luca", token="tok", scope="agent:bot-a")
    with pytest.raises(EmergencyStopError):
        ks.guard("bot-a")
    ks.guard("bot-b")  # 其他 Agent 不受影响
    with pytest.raises(AuthError):  # 反例：错误 token 不得解除
        ks.disengage(actor="x", token="wrong", scope="agent:bot-a")


def test_killswitch_independent_of_team_store(tmp_path):
    # 停机文件独立于 Team 数据目录：Team 库损坏不影响停机判定
    ks = KillSwitch(str(tmp_path / "outside" / "ks.json"), control_token="tok")
    ks.engage(actor="luca", token="tok", scope="global")
    assert ks.engaged("bot-a") is True
