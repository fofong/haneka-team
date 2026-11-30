"""In-conversation history search via GET /v1/conversations/{gid}/messages?q=."""
from fastapi.testclient import TestClient

from haneka_team.server import create_app

SECRET = "search-test-secret"


def _client(tmp_path):
    app = create_app(str(tmp_path / "search.db"), login_secret=SECRET, local_only=True)
    return TestClient(app, base_url="http://127.0.0.1")


def _login(client, name):
    token = client.post("/v1/login", json={"name": name, "secret": SECRET}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _group(client, headers, name="讨论群"):
    response = client.post("/v1/conversations", headers=headers,
                           json={"name": name, "mode": "free_discussion", "role_ids": []})
    assert response.status_code == 200
    return response.json()["conversation_id"]


def test_messages_search_filters_by_substring(tmp_path):
    client = _client(tmp_path)
    a = _login(client, "沣锅")
    gid = _group(client, a)
    for text in ["今晚开会讨论方案A", "午饭吃面", "方案A 细节再对一下"]:
        assert client.post(f"/v1/conversations/{gid}/messages", headers=a,
                           json={"text": text}).status_code == 200

    hits = client.get(f"/v1/conversations/{gid}/messages?q=方案A", headers=a).json()["items"]
    assert [m["text"] for m in hits] == ["今晚开会讨论方案A", "方案A 细节再对一下"]
    assert all(m["sender"] == "沣锅" for m in hits)

    none = client.get(f"/v1/conversations/{gid}/messages?q=不存在关键词", headers=a).json()
    assert none["items"] == [] and none["has_more"] is False

    # 无 q 时行为不变：全量返回
    everything = client.get(f"/v1/conversations/{gid}/messages", headers=a).json()["items"]
    assert len(everything) == 3


def test_messages_search_respects_membership_and_recall(tmp_path):
    client = _client(tmp_path)
    a = _login(client, "沣锅")
    c = _login(client, "路人")
    gid = _group(client, a)
    message = client.post(f"/v1/conversations/{gid}/messages", headers=a,
                          json={"text": "秘密方案"}).json()
    assert client.get(f"/v1/conversations/{gid}/messages?q=秘密", headers=c).status_code == 403

    client.post(f"/v1/conversations/{gid}/messages/{message['message_id']}/recall", headers=a)
    hits = client.get(f"/v1/conversations/{gid}/messages?q=秘密", headers=a).json()["items"]
    assert len(hits) == 1 and hits[0]["recalled"] is True


def test_messages_search_pagination(tmp_path):
    client = _client(tmp_path)
    a = _login(client, "沣锅")
    gid = _group(client, a)
    for i in range(5):
        client.post(f"/v1/conversations/{gid}/messages", headers=a, json={"text": f"关键词{i}"})
    page = client.get(f"/v1/conversations/{gid}/messages?q=关键词&limit=2", headers=a).json()
    assert [m["text"] for m in page["items"]] == ["关键词0", "关键词1"]
    assert page["has_more"] is True
    nxt = client.get(f"/v1/conversations/{gid}/messages?q=关键词&limit=2"
                     f"&cursor={page['next_cursor']}", headers=a).json()
    assert [m["text"] for m in nxt["items"]] == ["关键词2", "关键词3"]
