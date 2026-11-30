"""Human friends + friend requests + human<->human direct conversations (QQ-style)."""
from fastapi.testclient import TestClient

from haneka_team.server import create_app

SECRET = "friends-test-secret"


def _client(tmp_path):
    app = create_app(str(tmp_path / "friends.db"), login_secret=SECRET, local_only=True)
    return TestClient(app, base_url="http://127.0.0.1")


def _login(client, name):
    token = client.post("/v1/login", json={"name": name, "secret": SECRET}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _request(client, frm, to):
    return client.post("/v1/friend-requests", headers=frm, json={"to": to})


def _incoming(client, headers):
    return client.get("/v1/friend-requests", headers=headers).json()["incoming"]


def _friends(client, headers):
    return {f["name"] for f in client.get("/v1/friends", headers=headers).json()}


def test_friend_request_approve_makes_both_sides_friends(tmp_path):
    client = _client(tmp_path)
    a, b = _login(client, "沣锅"), _login(client, "小云")

    assert _request(client, a, "小云").status_code == 200
    assert _incoming(client, b) == [{"from": "沣锅", "to": "小云"}]
    assert _incoming(client, a) == []

    assert client.post("/v1/friend-requests/沣锅/approve", headers=b).status_code == 200
    assert "小云" in _friends(client, a)
    assert "沣锅" in _friends(client, b)
    assert _incoming(client, b) == []


def test_friend_request_rejects_self_duplicates_and_unknown(tmp_path):
    client = _client(tmp_path)
    a, b = _login(client, "沣锅"), _login(client, "小云")

    assert _request(client, a, "沣锅").status_code == 400
    assert _request(client, a, "幽灵").status_code == 404
    assert _request(client, a, "小云").status_code == 200
    assert _request(client, a, "小云").json()["error"] == "REQUEST_PENDING"
    client.post("/v1/friend-requests/沣锅/approve", headers=b)
    assert _request(client, a, "小云").json()["error"] == "ALREADY_FRIENDS"


def test_decline_leaves_no_edge(tmp_path):
    client = _client(tmp_path)
    a, b = _login(client, "沣锅"), _login(client, "小云")
    _request(client, a, "小云")
    assert client.post("/v1/friend-requests/沣锅/decline", headers=b).status_code == 200
    assert _incoming(client, b) == []
    assert _friends(client, a) == set() and _friends(client, b) == set()
    # 拒绝后可以重新申请
    assert _request(client, a, "小云").status_code == 200


def test_only_target_can_approve(tmp_path):
    client = _client(tmp_path)
    a, b = _login(client, "沣锅"), _login(client, "小云")
    _login(client, "路人")
    _request(client, a, "小云")
    stranger = _login(client, "路人")
    assert client.post("/v1/friend-requests/沣锅/approve", headers=stranger).status_code == 404


def test_human_direct_conversation_is_idempotent_and_private(tmp_path):
    client = _client(tmp_path)
    a, b = _login(client, "沣锅"), _login(client, "小云")
    c = _login(client, "路人")

    assert client.post("/v1/friends/小云/conversation", headers=a).status_code == 403  # 未加好友
    _request(client, a, "小云")
    client.post("/v1/friend-requests/沣锅/approve", headers=b)

    first = client.post("/v1/friends/小云/conversation", headers=a).json()
    second = client.post("/v1/friends/小云/conversation", headers=a).json()
    assert first["conversation_id"] == second["conversation_id"]
    assert first["conversation_type"] == "direct"
    assert first["name"] == "小云"  # QQ 语义：对方视角显示对方名字
    gid = first["conversation_id"]

    assert client.post(f"/v1/conversations/{gid}/messages", headers=a,
                       json={"text": "在吗"}).status_code == 200
    msgs = client.get(f"/v1/conversations/{gid}/messages", headers=b).json()["items"]
    assert [m["text"] for m in msgs] == ["在吗"]
    assert client.get(f"/v1/conversations/{gid}/messages", headers=c).status_code == 403
    assert gid not in {x["conversation_id"] for x in
                       client.get("/v1/conversations", headers=c).json()}
    assert gid in {x["conversation_id"] for x in
                   client.get("/v1/conversations", headers=b).json()}


def test_human_direct_unread_and_mark_read(tmp_path):
    client = _client(tmp_path)
    a, b = _login(client, "沣锅"), _login(client, "小云")
    _request(client, a, "小云")
    client.post("/v1/friend-requests/沣锅/approve", headers=b)
    gid = client.post("/v1/friends/小云/conversation", headers=a).json()["conversation_id"]
    client.post(f"/v1/conversations/{gid}/messages", headers=a, json={"text": "hi"})

    conv_b = next(x for x in client.get("/v1/conversations", headers=b).json()
                  if x["conversation_id"] == gid)
    assert conv_b["unread_count"] == 1
    assert client.post(f"/v1/conversations/{gid}/read", headers=b, json={}).status_code == 200
    conv_b = next(x for x in client.get("/v1/conversations", headers=b).json()
                  if x["conversation_id"] == gid)
    assert conv_b["unread_count"] == 0


def test_friend_state_survives_restart(tmp_path):
    client = _client(tmp_path)
    a, b = _login(client, "沣锅"), _login(client, "小云")
    _request(client, a, "小云")
    client.post("/v1/friend-requests/沣锅/approve", headers=b)

    again = TestClient(create_app(str(tmp_path / "friends.db"), login_secret=SECRET,
                                  local_only=True), base_url="http://127.0.0.1")
    a2, b2 = _login(again, "沣锅"), _login(again, "小云")
    assert "小云" in _friends(again, a2)
    gid = again.post("/v1/friends/小云/conversation", headers=a2).json()["conversation_id"]
    assert again.post(f"/v1/conversations/{gid}/messages", headers=a2,
                      json={"text": "重启后"}).status_code == 200


def test_users_search_excludes_self(tmp_path):
    client = _client(tmp_path)
    a = _login(client, "沣锅")
    _login(client, "小云")
    names = {u["name"] for u in client.get("/v1/users", headers=a).json()}
    assert names == {"小云"}
    hit = {u["name"] for u in client.get("/v1/users?q=小", headers=a).json()}
    assert hit == {"小云"}
    assert client.get("/v1/users?q=zzz", headers=a).json() == []
