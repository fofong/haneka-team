"""Friend removal + per-viewer remark (QQ 备注名)."""
from fastapi.testclient import TestClient

from haneka_team.server import create_app

SECRET = "friend-ops-test-secret"


def _client(tmp_path):
    app = create_app(str(tmp_path / "fops.db"), login_secret=SECRET, local_only=True)
    return TestClient(app, base_url="http://127.0.0.1")


def _login(client, name):
    token = client.post("/v1/login", json={"name": name, "secret": SECRET}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _befriend(client, a, b, a_name="沣锅", b_name="小云"):
    assert client.post("/v1/friend-requests", headers=a, json={"to": b_name}).status_code == 200
    assert client.post(f"/v1/friend-requests/{a_name}/approve", headers=b).status_code == 200


def _friends(client, headers):
    return {f["name"]: f for f in client.get("/v1/friends", headers=headers).json()}


def test_remark_is_per_viewer_and_shows_in_dm_title(tmp_path):
    client = _client(tmp_path)
    a, b = _login(client, "沣锅"), _login(client, "小云")
    _befriend(client, a, b)

    assert client.put("/v1/friends/小云/remark", headers=a, json={"remark": "云姐"}).status_code == 200
    assert _friends(client, a)["小云"]["remark"] == "云姐"
    # 反向不受影响（QQ 语义：备注各记各的）
    assert _friends(client, b)["沣锅"]["remark"] == ""

    conv = client.post("/v1/friends/小云/conversation", headers=a).json()
    assert conv["name"] == "云姐"  # 私聊标题优先备注名
    conv_b = client.post("/v1/friends/沣锅/conversation", headers=b).json()
    assert conv_b["name"] == "沣锅" and conv_b["conversation_id"] == conv["conversation_id"]

    # 清空备注回落到本名
    client.put("/v1/friends/小云/remark", headers=a, json={"remark": ""})
    assert _friends(client, a)["小云"]["remark"] == ""
    assert client.post("/v1/friends/小云/conversation", headers=a).json()["name"] == "小云"


def test_remark_validation_and_unknown_friend(tmp_path):
    client = _client(tmp_path)
    a = _login(client, "沣锅")
    assert client.put("/v1/friends/幽灵/remark", headers=a, json={"remark": "x"}).status_code == 404
    assert client.put("/v1/friends/沣锅/remark", headers=a, json={"remark": "x"}).status_code == 400
    assert client.put("/v1/friends/幽灵/remark", headers=a, json={"remark": 123}).status_code == 422


def test_remove_friend_both_directions(tmp_path):
    client = _client(tmp_path)
    a, b = _login(client, "沣锅"), _login(client, "小云")
    _befriend(client, a, b)
    gid = client.post("/v1/friends/小云/conversation", headers=a).json()["conversation_id"]

    assert client.delete("/v1/friends/小云", headers=a).status_code == 200
    assert "小云" not in _friends(client, a)
    assert "沣锅" not in _friends(client, b)  # 无向边：双向同时解除
    assert client.delete("/v1/friends/小云", headers=a).status_code == 404
    # 历史私聊消息保留（事件溯源不删数据），但不能再以好友名义重开新私聊
    assert client.post(f"/v1/conversations/{gid}/messages", headers=a,
                       json={"text": "散伙后"}).status_code == 200
    assert client.post("/v1/friends/小云/conversation", headers=a).status_code == 403


def test_remark_survives_restart(tmp_path):
    client = _client(tmp_path)
    a, b = _login(client, "沣锅"), _login(client, "小云")
    _befriend(client, a, b)
    client.put("/v1/friends/小云/remark", headers=a, json={"remark": "云姐"})

    again = TestClient(create_app(str(tmp_path / "fops.db"), login_secret=SECRET,
                                  local_only=True), base_url="http://127.0.0.1")
    a2 = _login(again, "沣锅")
    assert _friends(again, a2)["小云"]["remark"] == "云姐"
