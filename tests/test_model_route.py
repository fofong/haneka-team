import httpx
import pytest

from haneka_team.model_route import ModelEndpoint, ModelRouteError, select_model

LOCAL_URL = "http://127.0.0.1:19876/v1"
SERVER_URL = "http://192.168.1.9:19876/v1"


@pytest.mark.parametrize(("local_status", "headers", "local_configured", "consent", "result", "hosts"), [
    (200, {}, True, False, "local", ["127.0.0.1"]),
    (404, {}, False, False, "server", ["192.168.1.9"]),
    (404, {}, True, False, "consent_required", ["127.0.0.1"]),
    (404, {}, True, True, "server", ["127.0.0.1", "192.168.1.9"]),
    (503, {"Retry-After": "15"}, True, True, "local_loading", ["127.0.0.1"]),
    (302, {"Location": "https://model.example/"}, True, False, "consent_required", ["127.0.0.1"]),
])
def test_select_model(local_status, headers, local_configured, consent, result, hosts):
    seen = []

    def handle(req):
        seen.append(req.url.host)
        assert req.method == "GET" and req.url.path == "/v1/models"
        if req.url.host == "127.0.0.1":
            return httpx.Response(local_status, json={"data": [{"id": "on-device"}]}, headers=headers)
        return httpx.Response(200, json={"data": [{"id": "shared"}]})

    local = ModelEndpoint.from_url(LOCAL_URL, "on-device", "local") if local_configured else None
    server = ModelEndpoint.from_url(SERVER_URL, "shared", "server")
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        if result in {"local", "server"}:
            assert select_model(client, local, server, allow_fallback=consent).kind == result
        else:
            with pytest.raises(ModelRouteError) as err:
                select_model(client, local, server, allow_fallback=consent)
            assert err.value.code == result
    assert seen == hosts


def test_counterexample_models_http_200_without_configured_model_is_not_ready():
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"data": [{"id": "wrong"}]}))
    with httpx.Client(transport=transport) as client, pytest.raises(ModelRouteError, match="不可用"):
        select_model(client, ModelEndpoint.from_url(LOCAL_URL, "expected", "local"), None)


@pytest.mark.parametrize("url", [
    "https://model.example/v1", "http://169.254.169.254/v1", "http://127.0.0.1:19876/v1?x=1",
    "http://test@192.168.1.9/v1", "http://192.168.1.9:0/v1", "http://192.168.1.9/other",
])
def test_counterexample_worker_rejects_unscoped_endpoints(url):
    with pytest.raises(ValueError):
        ModelEndpoint.from_url(url, "demo", "server")


def test_host66_like_lan_endpoint_is_not_a_user_local_model():
    with pytest.raises(ValueError):
        ModelEndpoint.from_url(SERVER_URL, "shared", "local")
