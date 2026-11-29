"""F1 契约面 /v1（前端规范 §7.1/§7.2/§7.3 + api_mapping §6 P0 缺口）。

覆盖：服务端认证（/v1/login /v1/me，不泄露账号存在性）、/v1/bootstrap 快照、
/v1/messages 游标分页 + clientMessageId 幂等（同键异体 409）、空文本 400、
不存在群 404、/v1/events REST 快照（高水位/截断）、WS 信封续传（protocolVersion/
streamId/eventId/seq 字符串/occurredAt）与跨群隔离。反例先红。
"""
import time

import pytest
from fastapi.testclient import TestClient

from haneka_team.model_route import ModelRouteError
from haneka_team.server import create_app

SECRET = "s3cret"


def _app(tmp_path, **kw):
    return create_app(str(tmp_path / "v1.db"), login_secret=SECRET, **kw)


def _client(tmp_path, **kw):
    app = _app(tmp_path, **kw)
    c = TestClient(app)
    tok = c.post("/v1/login", json={"name": "沣锅", "secret": SECRET}).json()["token"]
    return c, tok, app


def _hdr(tok):
    return {"Authorization": f"Bearer {tok}"}


def _group(c, tok, name="研发群", member="沣锅"):
    r = c.post("/groups", json={"name": name}, headers=_hdr(tok))
    assert r.status_code == 200
    gid = r.json()["group_id"]
    assert c.post(f"/groups/{gid}/members", json={"kind": "human", "name": member},
                  headers=_hdr(tok)).status_code == 200
    return gid


# ---------- 登录与身份 ----------

def test_login_wrong_secret_generic_401(tmp_path):
    c = TestClient(_app(tmp_path))
    c.post("/v1/login", json={"name": "沣锅", "secret": SECRET})  # 主体存在
    r_known = c.post("/v1/login", json={"name": "沣锅", "secret": "bad"})
    r_unknown = c.post("/v1/login", json={"name": "查无此人", "secret": "bad"})
    assert r_known.status_code == r_unknown.status_code == 401
    # 不泄露账号存在性：两者响应体一致
    assert r_known.json() == r_unknown.json() == {"error": "invalid_credentials"}


def test_login_me_roundtrip_and_bearer_required(tmp_path):
    c, tok, _ = _client(tmp_path)
    assert tok
    r = c.get("/v1/me", headers=_hdr(tok))
    assert r.status_code == 200 and r.json()["name"] == "沣锅"
    assert c.get("/v1/me").status_code == 401
    assert c.get("/v1/me", headers=_hdr(tok + "x")).status_code == 401
    assert c.get("/v1/me", headers={"Authorization": "Basic abc"}).status_code == 401


def test_me_expired_token_401(tmp_path):
    c, tok, app = _client(tmp_path)
    short = app.state.v1_identity.issue_token("沣锅", "haneka-team-v1", ttl=-1)
    assert c.get("/v1/me", headers=_hdr(short)).status_code == 401


def test_login_dev_mode_without_secret(tmp_path):
    c = TestClient(create_app(str(tmp_path / "v1.db")))
    r = c.post("/v1/login", json={"name": "谁", "secret": ""})
    assert r.status_code == 200 and r.json()["auth_mode"] == "dev"


# ---------- bootstrap ----------

def test_bootstrap_snapshot(tmp_path):
    c, tok, _ = _client(tmp_path)
    gid = _group(c, tok)
    c.post("/groups", json={"name": "空群"}, headers=_hdr(tok))  # 无成员群：C10 不得出现在他人列表
    c.post("/friends", json={"name": "Haneka", "kind": "agent"}, headers=_hdr(tok))
    b = c.get("/v1/bootstrap", headers=_hdr(tok)).json()
    assert b["protocol_version"].startswith("haneka-team/")
    assert b["me"]["name"] == "沣锅"
    ids = [conv["conversation_id"] for conv in b["conversations"]]
    assert gid in ids
    assert all(conv["group_number"] for conv in b["conversations"])
    assert any(f["name"] == "Haneka" for f in b["friends"])
    assert b["credits"]["name"] == "沣锅"


def test_nonmember_isolation(tmp_path):
    """C10：非成员不得读/写/订阅群，会话列表不跨账号泄露。"""
    c, tok, _ = _client(tmp_path)
    gid = _group(c, tok)
    c.post(f"/v1/conversations/{gid}/messages", headers=_hdr(tok), json={"text": "内部消息"})
    tok2 = c.post("/v1/login", json={"name": "路人", "secret": SECRET}).json()["token"]
    assert c.get(f"/v1/conversations/{gid}/messages", headers=_hdr(tok2)).status_code == 403
    assert c.post(f"/v1/conversations/{gid}/messages", headers=_hdr(tok2),
                  json={"text": "越权"}).status_code == 403
    assert c.get(f"/v1/conversations/{gid}/events", headers=_hdr(tok2)).status_code == 403
    convs = c.get("/v1/conversations", headers=_hdr(tok2)).json()
    assert gid not in [x["conversation_id"] for x in convs]
    b = c.get("/v1/bootstrap", headers=_hdr(tok2)).json()
    assert gid not in [x["conversation_id"] for x in b["conversations"]]
    with c.websocket_connect("/v1/ws/" + gid + "?token=" + tok2) as ws:
        assert ws.receive_json() == {"type": "error", "error": "FORBIDDEN"}


def test_group_members_tasks_and_approvals_are_member_scoped(tmp_path):
    app = create_app(str(tmp_path / "scoped.db"), login_secret=SECRET)
    c = TestClient(app)
    tok = c.post("/v1/login", json={"name": "沣锅", "secret": SECRET}).json()["token"]
    gid = _group(c, tok)
    assert c.post(f"/groups/{gid}/members", json={"kind": "agent", "name": "执行Agent"},
                  headers=_hdr(tok)).status_code == 200
    assert c.post(f"/groups/{gid}/approvals", json={"requester": "执行Agent", "tool": "read_file",
                   "args": {"path": "report.md"}, "title": "读取报告", "why": "生成摘要"},
                  headers=_hdr(tok)).status_code == 200

    members = c.get(f"/v1/conversations/{gid}/members", headers=_hdr(tok))
    assert members.status_code == 200
    assert {m["name"] for m in members.json()} == {"沣锅", "执行Agent"}
    approvals = c.get(f"/v1/conversations/{gid}/approvals", headers=_hdr(tok))
    assert approvals.status_code == 200 and approvals.json()[0]["requester"] == "执行Agent"
    assert c.get("/v1/tasks", headers=_hdr(tok)).json() == []

    outsider = c.post("/v1/login", json={"name": "路人", "secret": SECRET}).json()["token"]
    assert c.get(f"/v1/conversations/{gid}/members", headers=_hdr(outsider)).status_code == 403
    assert c.get(f"/v1/conversations/{gid}/approvals", headers=_hdr(outsider)).status_code == 403
    assert c.get("/v1/approvals", headers=_hdr(outsider)).json() == []


def test_task_intake_is_explicit_and_idempotent(tmp_path):
    app = create_app(str(tmp_path / "task-intake.db"), login_secret=SECRET,
                     local_only=True, local_task_execution=True)
    c = TestClient(app, base_url="http://127.0.0.1")
    tok = c.post("/v1/login", json={"name": "沣锅", "secret": SECRET}).json()["token"]
    gid = _group(c, tok)
    c.post(f"/groups/{gid}/members", json={"kind": "agent", "name": "执行Agent"}, headers=_hdr(tok))
    body = {"group_id": gid, "assignee": "执行Agent", "title": "整理交付清单",
            "brief": "列出交付文件和待验收项。", "client_task_id": "task-1"}
    first = c.post("/v1/tasks", json=body, headers=_hdr(tok))
    replay = c.post("/v1/tasks", json=body, headers=_hdr(tok))
    assert first.status_code == replay.status_code == 200
    assert first.json()["task_id"] == replay.json()["task_id"]
    assert first.json()["status"] == "queued"
    assert first.json()["group_name"] == "研发群"
    listed = c.get("/v1/tasks", headers=_hdr(tok))
    assert [t["task_id"] for t in listed.json()] == [first.json()["task_id"]]
    assert c.get(f"/v1/conversations/{gid}/tasks", headers=_hdr(tok)).json() == listed.json()

    conflict = c.post("/v1/tasks", json={**body, "title": "替换任务标题"}, headers=_hdr(tok))
    assert conflict.status_code == 409 and conflict.json() == {"error": "CONFLICT"}
    non_agent = c.post("/v1/tasks", json={**body, "assignee": "沣锅", "client_task_id": "task-2"},
                       headers=_hdr(tok))
    assert non_agent.status_code == 400 and non_agent.json() == {"error": "ASSIGNEE_NOT_AGENT"}
    assert c.post("/v1/tasks", json={**body, "group_id": "other-group", "client_task_id": "task-3"},
                  headers=_hdr(tok)).status_code == 404


def test_task_intake_disabled_by_default(tmp_path):
    c, tok, _ = _client(tmp_path)
    gid = _group(c, tok)
    body = {"group_id": gid, "assignee": "Agent", "title": "t", "brief": "b", "client_task_id": "x"}
    r = c.post("/v1/tasks", json=body, headers=_hdr(tok))
    assert r.status_code == 403 and r.json() == {"error": "TASK_INTAKE_DISABLED"}


# ---------- 消息：游标分页 / 幂等 / 校验 ----------

def test_messages_cursor_pagination_no_gap_no_dup(tmp_path):
    c, tok, _ = _client(tmp_path)
    gid = _group(c, tok)
    for i in range(5):
        r = c.post(f"/v1/conversations/{gid}/messages", headers=_hdr(tok),
                   json={"text": f"m{i}"})
        assert r.status_code == 200
    seen, cursor = [], None
    for _ in range(10):
        params = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        page = c.get(f"/v1/conversations/{gid}/messages", headers=_hdr(tok), params=params).json()
        seen += [m["text"] for m in page["items"]]
        if page["next_cursor"]:
            cursor = page["next_cursor"]
        if not page["has_more"]:
            break
    assert seen == ["m0", "m1", "m2", "m3", "m4"]
    tail = c.get(f"/v1/conversations/{gid}/messages", headers=_hdr(tok),
                 params={"cursor": cursor, "limit": 2}).json()
    assert tail["items"] == [] and tail["has_more"] is False


def test_client_message_id_idempotent_replay(tmp_path):
    c, tok, _ = _client(tmp_path)
    gid = _group(c, tok)
    body = {"text": "只发一次", "client_message_id": "cm-1"}
    a = c.post(f"/v1/conversations/{gid}/messages", headers=_hdr(tok), json=body).json()
    b = c.post(f"/v1/conversations/{gid}/messages", headers=_hdr(tok), json=body).json()
    assert a["message_id"] == b["message_id"]
    msgs = c.get(f"/v1/conversations/{gid}/messages", headers=_hdr(tok)).json()["items"]
    assert [m["text"] for m in msgs] == ["只发一次"]


def test_client_message_id_conflict_different_payload_409(tmp_path):
    c, tok, _ = _client(tmp_path)
    gid = _group(c, tok)
    c.post(f"/v1/conversations/{gid}/messages", headers=_hdr(tok),
           json={"text": "A", "client_message_id": "cm-2"})
    r = c.post(f"/v1/conversations/{gid}/messages", headers=_hdr(tok),
               json={"text": "B", "client_message_id": "cm-2"})
    assert r.status_code == 409 and r.json()["error"] == "CONFLICT"


def test_message_validation(tmp_path):
    c, tok, _ = _client(tmp_path)
    gid = _group(c, tok)
    assert c.post(f"/v1/conversations/{gid}/messages", headers=_hdr(tok),
                  json={"text": "   "}).status_code == 400
    assert c.post("/v1/conversations/no-such/messages", headers=_hdr(tok),
                  json={"text": "x"}).status_code == 404
    assert c.get("/v1/conversations/no-such/messages", headers=_hdr(tok)).status_code == 404
    assert c.post(f"/v1/conversations/{gid}/messages", headers=_hdr(tok),
                  json={"text": "x", "reply_to": "ghost"}).status_code == 400


def test_sender_comes_from_auth_not_body(tmp_path):
    c, tok, _ = _client(tmp_path)
    gid = _group(c, tok)
    r = c.post(f"/v1/conversations/{gid}/messages", headers=_hdr(tok),
               json={"text": "hi", "sender": "冒充者"})
    assert r.status_code == 422  # extra=forbid：身份字段不接受客户端自声明


def test_group_reply_and_recall_preserve_thread_without_replaying_text(tmp_path):
    c, owner, _ = _client(tmp_path)
    gid = _group(c, owner)
    url = f"/v1/conversations/{gid}"
    c.post(f"/groups/{gid}/members", json={"kind": "human", "name": "小云"}).raise_for_status()
    peer = c.post("/v1/login", json={"name": "小云", "secret": SECRET}).json()["token"]
    original_text = "待撤回的原文"
    first_body = {"text": original_text, "client_message_id": "original-1"}
    first = c.post(url + "/messages", headers=_hdr(owner), json=first_body).json()
    mid = first["message_id"]
    recall = f"{url}/messages/{mid}/recall"
    reply_body = {"text": "已读，收到", "reply_to": mid, "client_message_id": "reply-1"}

    other = _group(c, peer, name="另一群", member="小云")
    assert c.post(f"/v1/conversations/{other}/messages", headers=_hdr(peer),
                  json=reply_body).status_code == 400
    reply = c.post(url + "/messages", headers=_hdr(peer), json=reply_body)
    assert reply.status_code == 200 and reply.json()["thread_id"] == first["thread_id"]
    assert c.post(recall, headers=_hdr(peer)).status_code == 403
    assert c.post(url + "/messages", headers=_hdr(peer), json=first_body).status_code == 409
    assert c.post(recall, headers=_hdr(owner)).raise_for_status().json() == {"ok": True}
    assert c.post(recall, headers=_hdr(owner)).raise_for_status().json() == {"ok": True}

    assert c.post(url + "/messages", headers=_hdr(peer), json=reply_body).json()["message_id"] == reply.json()["message_id"]
    assert c.post(url + "/messages", headers=_hdr(peer),
                  json={**reply_body, "client_message_id": "new-reply"}).status_code == 400
    rows = c.get(url + "/messages", headers=_hdr(peer)).json()["items"]
    assert rows[0]["recalled"] and rows[0]["text"] == ""
    assert rows[1]["reply_to"] == mid and rows[1]["text"] == reply_body["text"]
    assert c.post(url + "/messages", headers=_hdr(owner), json=first_body).json()["text"] == ""

    events = c.get(url + "/events", headers=_hdr(peer)).json()["items"]
    assert original_text not in repr(events)
    assert sum(e["payload"]["event"]["kind"] == "message.recalled" for e in events) == 1
    with c.websocket_connect(f"/v1/ws/{gid}?token={peer}") as ws:
        assert ws.receive_json()["type"] == "hello"
        for _ in events:
            assert original_text not in repr(ws.receive_json())


def test_explicit_group_agent_reply_is_threaded_and_idempotent(tmp_path):
    calls = []

    def reply(prompt, name):
        calls.append((prompt, name))
        return "模型返回的测试文字"

    c = TestClient(_app(tmp_path, local_only=True, group_reply=reply), base_url="http://127.0.0.1")
    tok = c.post("/v1/login", json={"name": "沣锅", "secret": SECRET}).raise_for_status().json()["token"]
    gid = _group(c, tok)
    c.post(f"/groups/{gid}/members", json={"kind": "agent", "name": "验收助手"}).raise_for_status()
    url = f"/v1/conversations/{gid}/messages"
    c.post(url, headers=_hdr(tok), json={"text": "普通群消息"}).raise_for_status()
    assert calls == []

    body = {"text": "@验收助手 你好", "client_message_id": "explicit-agent"}
    first = c.post(url, headers=_hdr(tok), json=body).raise_for_status().json()
    retry = c.post(url, headers=_hdr(tok), json=body).raise_for_status().json()
    assert first["agent_reply"] == {"state": "pending", "agent": "验收助手"}
    assert retry["agent_reply"] == {"state": "answered", "agent": "验收助手"}
    rows = c.get(url, headers=_hdr(tok)).raise_for_status().json()["items"]
    answer = rows[-1]
    assert answer["sender"] == "验收助手" and answer["reply_to"] == first["message_id"]
    assert answer["thread_id"] == first["thread_id"] and answer["text"] == "模型返回的测试文字"
    assert len(calls) == 1 and [m["text"] for m in rows].count(answer["text"]) == 1


def test_unavailable_group_model_preserves_message_without_fake_reply(tmp_path):
    def reply(_prompt, _agent):
        raise ModelRouteError("local_unavailable", "internal details")

    c = TestClient(_app(tmp_path, local_only=True, group_reply=reply), base_url="http://127.0.0.1")
    tok = c.post("/v1/login", json={"name": "沣锅", "secret": SECRET}).raise_for_status().json()["token"]
    gid = _group(c, tok)
    c.post(f"/groups/{gid}/members", json={"kind": "agent", "name": "验收助手"}).raise_for_status()
    root = f"/v1/conversations/{gid}"
    body = {"text": "@验收助手 你好", "client_message_id": "unavailable-agent"}
    c.post(root + "/messages", headers=_hdr(tok), json=body).raise_for_status()
    items = c.get(root + "/messages", headers=_hdr(tok)).raise_for_status().json()["items"]
    assert [m["text"] for m in items] == [body["text"]]
    events = c.get(root + "/events", headers=_hdr(tok)).raise_for_status().json()["items"]
    states = [e["payload"]["event"]["payload"]["state"] for e in events
              if e["payload"]["event"]["kind"] == "chat.reply.changed"]
    assert states == ["pending", "failed"] and "internal details" not in repr(events)


def test_collaborative_group_discusses_and_submits_role_based_delivery(tmp_path):
    calls = []

    def reply(prompt, name):
        calls.append((prompt, name))
        return {"方案助手": "先核对需求，再列出交付项。", "交付助手": "交付：需求核对表。"}[name]

    app = _app(tmp_path, local_only=True, local_task_execution=True, group_reply=reply)
    c = TestClient(app, base_url="http://127.0.0.1")
    tok = c.post("/v1/login", json={"name": "沣锅", "secret": SECRET}).raise_for_status().json()["token"]
    gid = c.post("/groups", json={"name": "协作群", "mode": "collaborative"}).raise_for_status().json()["group_id"]
    groups = app.state.groups
    groups.add_member(gid, "human", "沣锅")
    groups.add_member(gid, "agent", "方案助手", capabilities=["plan"])
    groups.add_member(gid, "agent", "交付助手", capabilities=["deliver"])
    headers = _hdr(tok)
    root = f"/v1/conversations/{gid}"

    question = c.post(root + "/messages", headers=headers,
                      json={"text": "怎么准备这一轮交付？"}).raise_for_status().json()
    messages = c.get(root + "/messages", headers=headers).json()["items"]
    assert [m["sender"] for m in messages] == ["沣锅", "方案助手", "交付助手"]
    assert all(m["reply_to"] == question["message_id"] for m in messages[1:])
    assert messages[1]["text"] in calls[1][0]
    assert [name for _, name in calls] == ["方案助手", "交付助手"]

    payload = {"group_id": gid, "assignee": "交付助手", "title": "整理清单",
               "brief": "列出交付项", "client_task_id": "collaboration-test"}
    started = c.post("/v1/tasks", headers=headers, json=payload).raise_for_status().json()
    repeated = c.post("/v1/tasks", headers=headers, json=payload).raise_for_status().json()
    assert started["task_id"] == repeated["task_id"]
    assert repeated["status"] == "awaiting_acceptance" and repeated["delivery"]["text"] == "交付：需求核对表。"
    assert [name for _, name in calls] == ["方案助手", "交付助手"] * 2
    assert messages[1]["text"] in calls[3][0]
    messages = c.get(root + "/messages", headers=headers).json()["items"]
    assert [m["sender"] for m in messages[-2:]] == ["方案助手", "交付助手"]
    events = c.get(root + "/events", headers=headers).json()["items"]
    assert "claim_digest" not in repr(events)


# ---------- 事件：REST 快照 + WS 信封 ----------

def _env(e, gid):
    assert e["protocolVersion"].startswith("haneka-team/")
    assert e["streamId"] == gid and e["conversationId"] == gid
    assert isinstance(e["seq"], str) and e["seq"].isdigit()
    assert e["eventId"]
    assert time.time() - float(e["occurredAt"]) < 3600
    assert e["payload"]["kind"] == "haneka-domain"


def test_rest_events_snapshot_highwater_truncated(tmp_path):
    c, tok, _ = _client(tmp_path)
    gid = _group(c, tok)
    for i in range(4):
        c.post(f"/v1/conversations/{gid}/messages", headers=_hdr(tok), json={"text": f"m{i}"})
    snap = c.get(f"/v1/conversations/{gid}/events", headers=_hdr(tok),
                 params={"since": 0, "limit": 2}).json()
    assert snap["truncated"] is True and snap["high_water"] > 0
    assert len(snap["items"]) == 2
    for e in snap["items"]:
        _env(e, gid)
    full = c.get(f"/v1/conversations/{gid}/events", headers=_hdr(tok),
                 params={"since": 0, "limit": 100}).json()
    assert full["truncated"] is False
    assert [e["payload"]["event"]["kind"] for e in full["items"]] == [
        "group.created", "member.joined", "message.created", "message.created",
        "message.created", "message.created"]


def test_ws_rejects_bad_token(tmp_path):
    c, _, _ = _client(tmp_path)
    with c.websocket_connect("/v1/ws/any?token=***") as ws:
        assert ws.receive_json() == {"type": "error", "error": "AUTH_REQUIRED"}


def test_ws_hello_replay_and_resume(tmp_path):
    c, tok, _ = _client(tmp_path)
    gid = _group(c, tok)
    c.post(f"/v1/conversations/{gid}/messages", headers=_hdr(tok), json={"text": "一"})
    with c.websocket_connect("/v1/ws/" + gid + "?token=" + tok) as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello" and hello["protocol_version"].startswith("haneka-team/")
        assert hello["stream_id"] == gid and hello["high_water"] > 0
        seen = [ws.receive_json() for _ in range(3)]
        for e in seen:
            _env(e, gid)
        assert [e["payload"]["event"]["kind"] for e in seen] == [
            "group.created", "member.joined", "message.created"]
        last = seen[-1]["seq"]
    c.post(f"/v1/conversations/{gid}/messages", headers=_hdr(tok), json={"text": "二"})
    with c.websocket_connect("/v1/ws/" + gid + "?token=" + tok + "&last_seq=" + last) as ws:
        ws.receive_json()  # hello
        e = ws.receive_json()
        assert e["payload"]["event"]["payload"]["text"] == "二"
        assert int(e["seq"]) > int(last)


def test_ws_cross_group_isolation(tmp_path):
    c, tok, _ = _client(tmp_path)
    g1 = _group(c, tok, "群一")
    g2 = _group(c, tok, "群二")
    c.post(f"/v1/conversations/{g2}/messages", headers=_hdr(tok), json={"text": "只属群二"})
    with c.websocket_connect("/v1/ws/" + g1 + "?token=" + tok) as ws:
        ws.receive_json()  # hello
        e = ws.receive_json()
        assert e["payload"]["event"]["kind"] == "group.created"
        assert e["conversationId"] == g1
        ws.close()
