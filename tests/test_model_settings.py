import json

import httpx
import pytest
from fastapi.testclient import TestClient

from haneka_team import cli
from haneka_team.model_route import ModelRouteError
from haneka_team.model_settings import (
    CloudGatewayRunner,
    ModelSettings,
    check_profile,
    choose_managed_model,
    parse_endpoint,
)
from haneka_team.server import create_app

LOCAL = {"url": "http://127.0.0.1:11434/v1", "model": "local-text"}
SHARED = {"url": "http://192.168.2.66:14331/v1", "model": "shared-text"}
CLOUD = {"url": "http://127.0.0.1:8765/v1/team-model", "model": "cloud-text"}
URL = "/local/model-settings"
HEADERS = {"origin": "http://127.0.0.1:18877", "x-haneka-model-settings": "1"}


def client(tmp_path, *, enabled=True):
    config = ModelSettings(tmp_path / "settings.json") if enabled else None
    app = create_app(str(tmp_path / "events.db"), local_only=True, model_settings=config)
    return TestClient(app, base_url=HEADERS["origin"], headers=HEADERS)


def test_model_settings_save_separately_and_reload_after_restart(tmp_path):
    with client(tmp_path) as team:
        assert 'data-model-settings' in team.get('/').text
        for kind, profile in (("local", LOCAL), ("server", SHARED), ("cloud", CLOUD)):
            assert team.put(f"{URL}/{kind}", json=profile).status_code == 200
    with client(tmp_path) as team:
        assert team.get(URL).json() == {"local": LOCAL, "server": SHARED, "cloud": CLOUD}
        assert team.delete(URL + "/local").status_code == 200
    assert ModelSettings(tmp_path / "settings.json").read() == {"local": None, "server": SHARED, "cloud": CLOUD}
    assert (tmp_path / 'settings.json').stat().st_mode & 0o777 == 0o600


def test_counterexample_management_is_local_and_requires_same_origin_for_ui_writes(tmp_path):
    with pytest.raises(ValueError, match="loopback"):
        create_app(str(tmp_path / "events.db"), model_settings=ModelSettings(tmp_path / "settings.json"))
    with client(tmp_path, enabled=False) as team:
        assert team.get(URL).status_code == 404
        assert 'data-model-settings="1"' not in team.get('/').text
    with client(tmp_path) as team:
        assert team.put(URL + "/local", json=LOCAL, headers={"Origin": "https://wrong.invalid"}).status_code == 403
        assert team.put(URL + "/local", json=LOCAL, headers={"x-haneka-model-settings": ""}).status_code == 403
        assert team.put(URL + "/local", json={**LOCAL, "api_key": "ignored-is-unsafe"}).status_code == 422
        assert team.get(URL).json()["local"] is None


@pytest.mark.parametrize('kind,bad', [('local', 'http://192.168.2.66/v1'), ('server', 'http://127.0.0.1/v1'),
                                     ('cloud', 'https://example.invalid/v1/team-model'),
                                     ('cloud', 'http://127.0.0.1:8765/v1/team-model?key=bad')])
def test_counterexample_destinations_are_classified_and_invalid_changes_do_not_save(tmp_path, kind, bad):
    with client(tmp_path) as team:
        assert team.put(f"{URL}/{kind}", json={"url": bad, "model": "bad"}).status_code == 422
        assert team.get(URL).json()[kind] is None


def test_managed_route_local_first_no_probe_of_other_services():
    calls = []

    def probe(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={"data": [{"id": LOCAL["model"]}]})

    with httpx.Client(transport=httpx.MockTransport(probe)) as http:
        route = choose_managed_model(http, {"local": LOCAL, "server": SHARED, "cloud": CLOUD},
                                     allow_fallback=False, allow_cloud=False)
    assert route.kind == "local"
    assert calls == [LOCAL['url'] + '/models']


def test_cloud_is_normal_route_when_unconfigured_locally_but_requires_paid_execution_consent(monkeypatch):
    calls = []
    monkeypatch.setenv("HANEKA_TEAM_CLOUD_GATEWAY_PORT", "8765")
    t = 'fixture-' + 'x' * 32
    monkeypatch.setenv("HANEKA_TEAM_CLOUD_GATEWAY_TOKEN", t)

    def probe(request):
        calls.append((request.method, str(request.url)))
        assert request.headers["authorization"] == "Bearer " + t
        return httpx.Response(200, json={"model": CLOUD['model'], "enabled": True, "mode": "cloud"})

    p = {"local": None, "server": None, "cloud": CLOUD}
    with httpx.Client(transport=httpx.MockTransport(probe)) as http:
        with pytest.raises(ModelRouteError, match="计费"):
            choose_managed_model(http, p, allow_fallback=False, allow_cloud=False)
        route = choose_managed_model(http, p, allow_fallback=False, allow_cloud=True)
    assert route.kind == 'cloud' and calls == [('GET', CLOUD['url'] + '/status')]


@pytest.mark.parametrize('mode,state', [('cloud', 'gateway_configured'), ('synthetic', 'gateway_synthetic'),
                                       ('unknown', 'down')])
def test_market_status_is_authenticated_configuration_not_provider_health(monkeypatch, mode, state):
    monkeypatch.setenv('HANEKA_TEAM_CLOUD_GATEWAY_PORT', '8765')
    monkeypatch.setenv('HANEKA_TEAM_CLOUD_GATEWAY_TOKEN', 'fixture-for-market-contract-test')
    status = {'enabled': True, 'model': CLOUD['model'], 'mode': mode}
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=status))) as http:
        assert check_profile(http, parse_endpoint('cloud', CLOUD)) == state


def test_counterexample_cloud_receipt_requires_integer_cost(monkeypatch):
    from haneka_team.host_agent import HostAgentError

    monkeypatch.setenv('HANEKA_TEAM_CLOUD_GATEWAY_PORT', '8765')
    monkeypatch.setenv('HANEKA_TEAM_CLOUD_GATEWAY_TOKEN', 'fixture-for-market-contract-test')
    receipt = {'model': CLOUD['model'], 'text': 'unverified usage', 'cost': True}
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=receipt))) as http:
        runner = CloudGatewayRunner(http, parse_endpoint('cloud', CLOUD))
        with pytest.raises(HostAgentError, match='不自动重试'):
            runner.run('fixture')


def test_counterexample_loading_local_or_unbound_cloud_never_contacts_another_service(monkeypatch):
    monkeypatch.setenv("HANEKA_TEAM_CLOUD_GATEWAY_PORT", "9876")
    monkeypatch.setenv("HANEKA_TEAM_CLOUD_GATEWAY_TOKEN", "fixture-value")
    calls = []

    def probe(request):
        calls.append(request.url.path)
        return httpx.Response(503, headers={"Retry-After": "4"})

    with httpx.Client(transport=httpx.MockTransport(probe)) as http:
        with pytest.raises(ModelRouteError, match="加载"):
            choose_managed_model(http, {"local": LOCAL, "server": None, "cloud": CLOUD},
                                 allow_fallback=True, allow_cloud=True)
        with pytest.raises(ModelRouteError, match="绑定"):
            choose_managed_model(http, {"local": None, "server": None, "cloud": CLOUD},
                                 allow_fallback=True, allow_cloud=True)
    assert calls == ["/v1/models"]


def test_settings_file_with_wrong_schema_does_not_turn_into_cloud_fallback(tmp_path):
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({"local": {"url": LOCAL["url"]}, "cloud": CLOUD}))
    with pytest.raises(ValueError):
        ModelSettings(path).read()


def test_cli_cannot_mix_saved_and_explicit_models(tmp_path, capsys):
    args = ['worker','run-core-once','--team-port','18877','--core-root',str(tmp_path),
            '--agent-id','writer','--task-id','a'*32,'--use-model-settings','--local-url',LOCAL['url']]
    assert cli.main(args) == 1
    assert '不能混用' in capsys.readouterr().err


def test_counterexample_paid_worker_requires_atomic_group_claim(capsys):
    args = ['worker', 'run-core-once', '--team-port', '18877', '--agent-id', 'writer', '--task-id', 'a'*32,
            '--use-model-settings', '--allow-cloud']
    assert cli.main(args) == 1
    assert '原子认领' in capsys.readouterr().err
