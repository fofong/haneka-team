"""Per-user unread counts driven by event-sourced read marks (QQ-style)."""
from fastapi.testclient import TestClient

from haneka_team.server import create_app

SECRET = "unread-test-secret"


def _app(tmp_path, *, group_reply=None):
    return create_app(str(tmp_path / "unread.db"), login_secret=SECRET,
                      local_only=True, group_reply=group_reply)


def _client(tmp_path, *, group_reply=None):
    app = _app(tmp_path, group_reply=group_reply)
    client = TestClient(app, base_url="http://127.0.0.1")
    token = client.post("/v1/login", json={"name": "沣锅", "secret": SECRET}).json()["token"]
    return client, app, {"Authorization": f"Bearer {token}"}


def _login(client, name):
    token = client.post("/v1/login", json={"name": name, "secret": SECRET}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _group(client, headers, name="讨论群"):
    response = client.post("/v1/conversations", headers=headers,
                           json={"name": name, "mode": "free_discussion", "role_ids": []})
    assert response.status_code == 200
    return response.json()["conversation_id"]


def _send(client, headers, gid, text):
    response = client.post(f"/v1/conversations/{gid}/messages", headers=headers, json={"text": text})
    assert response.status_code == 200
    return response.json()


def _conversation(client, headers, gid):
    conversations = client.get("/v1/conversations", headers=headers).json()
    return next(c for c in conversations if c["conversation_id"] == gid)


def _mark_read(client, headers, gid, seq=None):
    body = {} if seq is None else {"seq": seq}
    return client.post(f"/v1/conversations/{gid}/read", headers=headers, json=body)


def test_unread_counts_only_others_messages_and_clears_on_read(tmp_path):
    client, app, headers = _client(tmp_path)
    gid = _group(client, headers)
    _send(client, headers, gid, "我自己的第一条")
    _send(client, headers, gid, "我自己的第二条")
    assert _conversation(client, headers, gid)["unread_count"] == 0

    app.state.groups.add_member(gid, kind="human", name="小云")
    xiaoyun = _login(client, "小云")
    # 入群时的历史消息不算未读（QQ 语义：新成员对历史无红点）
    assert _conversation(client, xiaoyun, gid)["unread_count"] == 0

    _send(client, headers, gid, "给小云的新消息")
    assert _conversation(client, xiaoyun, gid)["unread_count"] == 1
    assert _conversation(client, headers, gid)["unread_count"] == 0

    assert _mark_read(client, xiaoyun, gid).status_code == 200
    assert _conversation(client, xiaoyun, gid)["unread_count"] == 0

    _send(client, headers, gid, "另一条")
    assert _conversation(client, xiaoyun, gid)["unread_count"] == 1


def test_read_mark_is_clamped_and_monotonic(tmp_path):
    client, app, headers = _client(tmp_path)
    gid = _group(client, headers)
    app.state.groups.add_member(gid, kind="human", name="小云")
    xiaoyun = _login(client, "小云")
    first = _send(client, headers, gid, "一")
    response = _mark_read(client, xiaoyun, gid, seq=first["group_seq"])
    assert response.status_code == 200
    assert response.json()["last_read"] == first["group_seq"]

    _send(client, headers, gid, "二")
    # 过期游标不得回退水位
    assert _mark_read(client, xiaoyun, gid, seq=0).json()["last_read"] == first["group_seq"]
    assert _conversation(client, xiaoyun, gid)["unread_count"] == 1
    # 超过群头的游标钳制到群头
    assert _mark_read(client, xiaoyun, gid, seq=9999).json()["last_read"] == 2
    assert _conversation(client, xiaoyun, gid)["unread_count"] == 0


def test_recalled_messages_leave_unread(tmp_path):
    client, app, headers = _client(tmp_path)
    gid = _group(client, headers)
    app.state.groups.add_member(gid, kind="human", name="小云")
    xiaoyun = _login(client, "小云")
    message = _send(client, xiaoyun, gid, "会被撤回")
    assert _conversation(client, headers, gid)["unread_count"] == 1
    assert client.post(f"/v1/conversations/{gid}/messages/{message['message_id']}/recall",
                       headers=xiaoyun).status_code == 200
    assert _conversation(client, headers, gid)["unread_count"] == 0


def test_read_endpoint_requires_membership(tmp_path):
    client, _app_instance, headers = _client(tmp_path)
    gid = _group(client, headers)
    stranger = _login(client, "路人")
    assert _mark_read(client, stranger, gid).status_code == 403


def test_read_marks_survive_restart(tmp_path):
    client, app, headers = _client(tmp_path)
    gid = _group(client, headers)
    app.state.groups.add_member(gid, kind="human", name="小云")
    xiaoyun = _login(client, "小云")
    _send(client, headers, gid, "重启前消息")
    assert _conversation(client, xiaoyun, gid)["unread_count"] == 1
    assert _mark_read(client, xiaoyun, gid).status_code == 200

    restarted = TestClient(_app(tmp_path), base_url="http://127.0.0.1")
    restarted_headers = _login(restarted, "小云")
    conversations = restarted.get("/v1/conversations", headers=restarted_headers).json()
    restored = next(c for c in conversations if c["conversation_id"] == gid)
    assert restored["unread_count"] == 0


def test_direct_conversation_unread_counts_agent_reply(tmp_path):
    calls = []
    client, _app_instance, headers = _client(
        tmp_path, group_reply=lambda prompt, name: calls.append((prompt, name)) or "收到，马上处理")
    role = client.post("/v1/agent-roles", headers=headers, json={
        "name": "方案助手", "persona": "规划", "duty": "方案", "capabilities": [], "skills": []}).json()
    gid = client.post(f"/v1/agent-roles/{role['role_id']}/conversation", headers=headers).json()["conversation_id"]

    assert _send(client, headers, gid, "帮我出个方案")["sender"] == "沣锅"
    conversation = _conversation(client, headers, gid)
    assert conversation["unread_count"] == 1  # Agent 的回复计入未读
    assert _mark_read(client, headers, gid).status_code == 200
    assert _conversation(client, headers, gid)["unread_count"] == 0
