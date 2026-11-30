"""Independent Agent roles, their private memory, and QQ-style group membership."""
import time

from fastapi.testclient import TestClient

from haneka_team.jobs import JobQueue
from haneka_team.server import create_app

SECRET = "role-test-secret"


def _client(tmp_path, *, local_only=True, group_reply=None):
    app = create_app(str(tmp_path / "roles.db"), login_secret=SECRET,
                     local_only=local_only, group_reply=group_reply)
    client = TestClient(app, base_url="http://127.0.0.1")
    token = client.post("/v1/login", json={"name": "沣锅", "secret": SECRET}).json()["token"]
    return client, app, {"Authorization": f"Bearer {token}"}


def _role(client, headers, name, *, skill="专属规则", memory=None):
    response = client.post("/v1/agent-roles", headers=headers, json={
        "name": name, "persona": f"{name} 的设定", "duty": f"{name} 的职责",
        "capabilities": ["plan"],
        "skills": [{"name": "工作技能", "instructions": skill}],
    })
    assert response.status_code == 200
    role = response.json()
    if memory:
        assert client.post(f"/v1/agent-roles/{role['role_id']}/memories", headers=headers,
                           json={"text": memory}).status_code == 200
    return role


def test_agent_role_crud_keeps_owner_private_and_persists(tmp_path):
    client, app, headers = _client(tmp_path)
    role = _role(client, headers, "方案助手")
    role_id = role["role_id"]
    assert "owner" not in role
    listed = client.get("/v1/agent-roles", headers=headers).json()
    assert len(listed) == 1
    assert {key: value for key, value in listed[0].items() if key != "qq_number"} == role
    assert listed[0]["qq_number"].isdigit() and len(listed[0]["qq_number"]) == 10

    updated = client.put(f"/v1/agent-roles/{role_id}", headers=headers, json={
        "name": "资深方案助手", "persona": "谨慎的规划师",
        "skills": [{"skill_id": role["skills"][0]["skill_id"], "name": "工作技能",
                    "instructions": "先校验前提", "enabled": False}],
    })
    assert updated.status_code == 200
    assert updated.json()["duty"] == "方案助手 的职责"
    assert updated.json()["skills"][0]["enabled"] is False

    second_token = client.post("/v1/login", json={"name": "小云", "secret": SECRET}).json()["token"]
    other = {"Authorization": f"Bearer {second_token}"}
    assert client.get("/v1/agent-roles", headers=other).json() == []
    assert client.get(f"/v1/agent-roles/{role_id}/memories", headers=other).status_code == 404

    restarted = TestClient(create_app(str(tmp_path / "roles.db"), login_secret=SECRET,
                                      local_only=True, group_reply=lambda _prompt, _name: "ok"),
                           base_url="http://127.0.0.1")
    login = restarted.post("/v1/login", json={"name": "沣锅", "secret": SECRET}).json()["token"]
    assert restarted.get("/v1/agent-roles", headers={"Authorization": f"Bearer {login}"}).json()[0]["name"] == "资深方案助手"


def test_group_invite_remove_preserves_role_and_memory_until_explicit_delete(tmp_path):
    client, _app_instance, headers = _client(tmp_path, group_reply=lambda _prompt, _name: "ok")
    role = _role(client, headers, "交付助手", memory="交付助手的私有记忆")
    group = client.post("/v1/conversations", headers=headers, json={
        "name": "交付协作群", "mode": "free_discussion", "role_ids": [role["role_id"]],
    })
    assert group.status_code == 200
    gid = group.json()["conversation_id"]
    members = client.get(f"/v1/conversations/{gid}/members", headers=headers).json()
    agent = next(member for member in members if member["kind"] == "agent")
    assert agent["role_id"] == role["role_id"] and agent["skills"][0]["name"] == "工作技能"
    assert client.post(f"/v1/conversations/{gid}/members", headers=headers,
                       json={"role_id": role["role_id"]}).status_code == 409
    assert client.delete(f"/v1/conversations/{gid}/members/{members[0]['member_id']}",
                         headers=headers).status_code == 409
    assert client.delete(f"/v1/agent-roles/{role['role_id']}", headers=headers).status_code == 409

    renamed = client.put(f"/v1/agent-roles/{role['role_id']}", headers=headers,
                         json={"name": "交付协调助手"})
    assert renamed.status_code == 200
    refreshed = client.get(f"/v1/conversations/{gid}/members", headers=headers).json()
    assert next(member for member in refreshed if member["kind"] == "agent")["name"] == "交付协调助手"

    assert client.delete(f"/v1/conversations/{gid}/members/{agent['member_id']}", headers=headers).status_code == 200
    memories = client.get(f"/v1/agent-roles/{role['role_id']}/memories", headers=headers).json()
    assert [item["text"] for item in memories] == ["交付助手的私有记忆"]
    assert client.delete(f"/v1/agent-roles/{role['role_id']}", headers=headers).json() == {"ok": True}


def test_agent_friend_opens_one_private_conversation_and_can_be_deleted(tmp_path):
    calls = []
    client, _app_instance, headers = _client(
        tmp_path, group_reply=lambda prompt, name: calls.append((prompt, name)) or "私聊回复")
    role = _role(client, headers, "方案助手", memory="只属于方案助手")
    path = f"/v1/agent-roles/{role['role_id']}/conversation"

    first = client.post(path, headers=headers)
    second = client.post(path, headers=headers)
    assert first.status_code == second.status_code == 200
    conversation = first.json()
    assert second.json()["conversation_id"] == conversation["conversation_id"]
    assert conversation["conversation_type"] == "direct"
    assert conversation["members_count"] == 2
    gid = conversation["conversation_id"]

    reply = client.post(f"/v1/conversations/{gid}/messages", headers=headers,
                        json={"text": "请给我一个方案"})
    assert reply.status_code == 200
    messages = client.get(f"/v1/conversations/{gid}/messages", headers=headers).json()["items"]
    assert [(message["sender"], message["text"]) for message in messages] == [
        ("沣锅", "请给我一个方案"), ("方案助手", "私聊回复"),
    ]
    assert len(calls) == 1 and calls[0][1] == "方案助手"

    assert client.delete(f"/v1/agent-roles/{role['role_id']}", headers=headers).json() == {"ok": True}
    assert client.get("/v1/bootstrap", headers=headers).json()["conversations"] == []
    assert client.get(f"/v1/conversations/{gid}/messages", headers=headers).status_code == 403


def test_agent_friend_private_conversation_is_owner_scoped(tmp_path):
    client, _app_instance, headers = _client(tmp_path)
    role = _role(client, headers, "私人助手")
    other_token = client.post("/v1/login", json={"name": "小云", "secret": SECRET}).json()["token"]
    other = {"Authorization": f"Bearer {other_token}"}

    assert client.post(f"/v1/agent-roles/{role['role_id']}/conversation",
                       headers=other).status_code == 404
    assert client.get("/v1/bootstrap", headers=other).json()["conversations"] == []


def test_group_reply_uses_only_the_speaking_roles_skill_and_memory(tmp_path):
    calls = []

    def reply(prompt, name):
        calls.append((prompt, name))
        return "角色已回复"

    client, _app_instance, headers = _client(tmp_path, group_reply=reply)
    speaker = _role(client, headers, "分析助手", skill="分析专属规则", memory="分析助手私有记忆")
    peer = _role(client, headers, "交付助手", skill="交付专属规则", memory="不应泄露的交付私有记忆")
    group = client.post("/v1/conversations", headers=headers, json={
        "name": "多 Agent 讨论", "mode": "collaborative",
        "role_ids": [speaker["role_id"], peer["role_id"]],
    }).json()
    gid = group["conversation_id"]
    sent = client.post(f"/v1/conversations/{gid}/messages", headers=headers,
                       json={"text": "@分析助手 请提出方案"})
    assert sent.status_code == 200
    assert len(calls) == 1 and calls[0][1] == "分析助手"
    prompt = calls[0][0]
    assert "分析专属规则" in prompt and "分析助手私有记忆" in prompt
    assert "交付专属规则" not in prompt and "不应泄露的交付私有记忆" not in prompt


def test_role_management_is_disabled_outside_local_preview(tmp_path):
    client = TestClient(create_app(str(tmp_path / "roles.db"), login_secret=SECRET))
    token = client.post("/v1/login", json={"name": "沣锅", "secret": SECRET}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/v1/bootstrap", headers=headers).json()["features"]["agent_role_management"] is False
    assert client.get("/v1/agent-roles", headers=headers).status_code == 403
    assert client.app.state.jobs is None


def test_pending_group_reply_resumes_after_preview_restart(tmp_path):
    db_path = tmp_path / "restart.db"

    def reply(_prompt, _agent):
        return "服务重启后恢复的回复"

    first = create_app(str(db_path), local_only=True, group_reply=reply)
    group = first.state.groups.create_group("重启恢复群", "free_discussion")
    first.state.groups.add_member(group["group_id"], "human", "沣锅")
    agent = first.state.groups.add_member(group["group_id"], "agent", "恢复助手")
    message = first.state.groups.post_message(group["group_id"], "沣锅", "请继续处理")
    queue = JobQueue(str(db_path))
    job = queue.enqueue("chat.group_reply", {
        "group_id": group["group_id"],
        "message_id": message["message_id"],
        "agent_member_ids": [agent["member_id"]],
        "display": "恢复助手",
    }, idempotency_key=f"chat-reply-job:{message['message_id']}")
    crashed_claim = queue.claim("crashed-preview", lease_seconds=0.01,
                                kind="chat.group_reply")
    assert crashed_claim["status"] == "running"
    time.sleep(0.02)
    queue._db.close()

    restarted = create_app(str(db_path), local_only=True, group_reply=reply)
    with TestClient(restarted, base_url="http://127.0.0.1") as client:
        token = client.post("/v1/login", json={"name": "沣锅", "secret": SECRET}).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        messages_url = f"/v1/conversations/{group['group_id']}/messages"
        for _ in range(200):
            rows = client.get(messages_url, headers=headers).json()["items"]
            if any(row["reply_to"] == message["message_id"] for row in rows):
                break
            time.sleep(0.01)

    reply_row = next(row for row in rows if row["reply_to"] == message["message_id"])
    assert reply_row["sender"] == "恢复助手"
    assert reply_row["text"] == "服务重启后恢复的回复"
    assert restarted.state.jobs.get(job["job_id"])["status"] == "done"
    assert restarted.state.jobs.get(job["job_id"])["fencing_token"] == 2
