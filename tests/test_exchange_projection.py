"""只读 Team 投影：协议错误不能变成结算或原始回包。"""
import json

import httpx
import pytest

from haneka_team.exchange_projection import ExchangeProjection, ExchangeUnavailable

BID = "a" * 32


@pytest.mark.parametrize(("business", "wire"), [
    ("PUBLISHED", "submitted"), ("CLAIMED", "working"),
    ("IN_PROGRESS", "working"), ("SUBMITTED", "working"),
    ("SETTLED", "completed"), ("REFUNDED", "rejected"),
])
def test_exchange_projects_business_state_only(business, wire):
    def upstream(request):
        req = json.loads(request.content)
        assert request.url == httpx.URL("http://127.0.0.1:12345/a2a")
        assert request.headers["Authorization"] == "Bearer test-peer"
        assert req == {"jsonrpc": "2.0", "id": req["id"], "method": "tasks/get", "params": {"id": BID}}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": req["id"], "result": {
            "id": BID, "status": {"state": wire}, "metadata": {"bounty_status": business},
            "artifacts": [{"claim_token": 42, "private_payload": "not for Team"}],
        }})

    adapter = ExchangeProjection(12345, "test-peer", {"example": BID}, transport=httpx.MockTransport(upstream))
    assert adapter.get("example") == {"task_id": BID, "status": business}


def test_counterexample_unknown_alias_is_not_sent_to_market():
    def upstream(_):
        pytest.fail("an unbound alias reached Market")

    bindings = {"example": BID}
    adapter = ExchangeProjection(12345, "test-peer", bindings, transport=httpx.MockTransport(upstream))
    bindings[BID] = "b" * 32
    with pytest.raises(KeyError):
        adapter.get(BID)


@pytest.mark.parametrize("fault", ["rpc-id", "task-id", "state", "unknown", "rpc-error", "redirect", "401", "too-large", "timeout"])
def test_counterexample_bad_market_reply_fails_closed(fault):
    calls = []

    def upstream(request):
        calls.append(request.url)
        rid = json.loads(request.content)["id"]
        if fault == "redirect":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:12346/elsewhere"})
        if fault == "401":
            return httpx.Response(401, text="private diagnostics")
        if fault == "too-large":
            return httpx.Response(200, content=b" " * (256 * 1024 + 1))
        if fault == "timeout":
            raise httpx.ReadTimeout("private diagnostics", request=request)
        body = {"jsonrpc": "2.0", "id": "different" if fault == "rpc-id" else rid, "result": {
            "id": "b" * 32 if fault == "task-id" else BID,
            "status": {"state": "working" if fault == "state" else "completed"},
            "metadata": {"bounty_status": "NEW_STATE" if fault == "unknown" else "SETTLED"},
        }}
        if fault == "rpc-error":
            body["error"] = {"code": -32001, "message": "private diagnostics"}
        return httpx.Response(200, json=body)

    adapter = ExchangeProjection(12345, "test-peer", {"example": BID}, transport=httpx.MockTransport(upstream))
    with pytest.raises(ExchangeUnavailable, match="^Task Exchange unavailable$"):
        adapter.get("example")
    assert len(calls) == 1
