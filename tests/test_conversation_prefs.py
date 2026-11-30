"""Per-user conversation preferences: pin (置顶) and mute (免打扰), event-sourced."""
from fastapi.testclient import TestClient

from haneka_team.server import create_app

SECRET = "prefs-test-secret"


def _client(tmp_path):
    app = create_app(str(tmp_path / "prefs.db"), login_secret=SECRET, local_only=True)
    return TestClient(app, base_url="http://127.0.0.1")


def _login(client, name):
    token = client.post("/v1/login", json={"name": name, "secret": SECRET}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _group(client, headers, name="讨论群"):
    response = client.post("/v1/conversations", headers=headers,
                           json={"name": name, "mode": "free_discussion", "role_ids": []})
    assert response.status_code == 200
    return response.json()["conversation_id"]


def _conversation(client, headers, gid):
    conversations = client.get("/v1/conversations", headers=headers).json()
    return next(c for c in conversations if c["conversation_id"] == gid)


def _set_prefs(client, headers, gid, body):
    return client.patch(f"/v1/conversations/{gid}/member-prefs", headers=headers, json=body)


def test_prefs_default_and_roundtrip(tmp_path):
    client = _client(tmp_path)
    a = _login(client, "沣锅")
    gid = _group(client, a)

    conv = _conversation(client, a, gid)
    assert conv["pinned"] is False and conv["muted"] is False

    response = _set_prefs(client, a, gid, {"pinned": True})
    assert response.status_code == 200
    assert response.json() == {"pinned": True, "muted": False}
    conv = _conversation(client, a, gid)
    assert conv["pinned"] is True and conv["muted"] is False

    assert _set_prefs(client, a, gid, {"pinned": False, "muted": True}).json() \
        == {"pinned": False, "muted": True}
    conv = _conversation(client, a, gid)
    assert conv["pinned"] is False and conv["muted"] is True


def test_prefs_are_per_member(tmp_path):
    client = _client(tmp_path)
    a = _login(client, "沣锅")
    gid = _group(client, a, "共享群")
    b = _login(client, "小云")
    # 小云未入群：403
    assert _set_prefs(client, b, gid, {"pinned": True}).status_code == 403


def test_prefs_survive_restart(tmp_path):
    client = _client(tmp_path)
    a = _login(client, "沣锅")
    gid = _group(client, a)
    _set_prefs(client, a, gid, {"pinned": True, "muted": True})

    again = TestClient(create_app(str(tmp_path / "prefs.db"), login_secret=SECRET,
                                  local_only=True), base_url="http://127.0.0.1")
    a2 = _login(again, "沣锅")
    conv = _conversation(again, a2, gid)
    assert conv["pinned"] is True and conv["muted"] is True


def test_prefs_validation(tmp_path):
    client = _client(tmp_path)
    a = _login(client, "沣锅")
    gid = _group(client, a)
    assert _set_prefs(client, a, gid, {"pinned": "yes"}).status_code == 422
    assert _set_prefs(client, a, gid, {"unknown": True}).status_code == 422
    assert _set_prefs(client, a, gid, {}).status_code == 200  # 空 body 幂等返回当前值
