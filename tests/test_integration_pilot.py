"""Optional integration checks against real sibling projects, with temporary state only."""
import os
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx
import pytest
from fastapi.testclient import TestClient

from haneka_team.cli import run_pending
from haneka_team.exchange_projection import ExchangeProjection
from haneka_team.model_route import ModelEndpoint, select_model
from haneka_team.native_core import NativeCoreRunner
from haneka_team.server import create_app


@contextmanager
def listener(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        t = Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            t.join()


def test_real_market_read_projection(tmp_path, monkeypatch):
    market = os.environ.get("HANEKA_TEST_MARKET_ROOT")
    if not market:
        pytest.skip("set HANEKA_TEST_MARKET_ROOT for real Market HTTP")
    monkeypatch.syspath_prepend(market)
    from creditd import vdc  # type: ignore[import-not-found]
    from creditd.marketd import Handler, Services  # type: ignore[import-not-found]

    key, peer = secrets.token_hex(32), secrets.token_hex(32)
    monkeypatch.setenv("MARKET_A2A_TOKENS", "team " + peer)
    monkeypatch.setenv("MARKET_ADMIN_TOKEN", key)
    svc = Services(str(tmp_path / "exchange.db"))
    handler = type("PreviewMarket", (Handler,), {"services": svc})
    with listener(handler) as port, httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as http:
        def post(url, **body):
            response = http.post(url, json=body, headers={"Authorization": "Bearer " + key})
            response.raise_for_status()
            return response.json()

        post("/v1/admin/topup", account="publisher", amount=3_000_000, idem_key="setup")
        seller_key = secrets.token_hex(32)
        post("/v1/admin/keys", taker_id="worker", secret_hex=seller_key)
        bindings = {}
        for alias in ("awaiting-review", "paid", "refunded"):
            task = post("/v1/bounties", publisher_id="publisher", title=alias, spec_md="test",
                        deliverable_spec="test result", max_rework=0, reward=500_000,
                        deadline=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
                        criteria=[{"id": "criteria", "desc": "提交完整的公开演示文本用于验收", "method": "checklist"}])
            bid = bindings[alias] = task["id"]
            assert len(bid) == 16  # Market's generated ID, not Team's 32-character ID.
            prefix = f"/v1/bounties/{bid}"
            lease = post(prefix + "/claim", taker_id="worker", approval_vdc=vdc.issue(seller_key, bid, "worker", "worker"))
            post(prefix + "/submit", taker_id="worker", claim_token=lease["claim_token"], artifacts={"text": "not for Team"})
            if alias != "awaiting-review":
                post(prefix + "/verdict", publisher_id="publisher", accept=alias == "paid")
        before = http.get("/v1/accounts/publisher").json()
        projection = ExchangeProjection(port, peer, bindings)
        assert projection.get("awaiting-review")["status"] == "SUBMITTED"
        with TestClient(create_app(str(tmp_path / "team.db"), local_only=True, exchange_preview=projection),
                        base_url="http://127.0.0.1") as team:
            assert '/exchange/preview' in team.get('/').text
            page = team.get("/exchange/preview")
            assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
            assert all(s in page.text for s in ("已交付 · 待验收", "Exchange 已结算", "已退款"))
            assert all(s not in page.text for s in ("claim_token", "not for Team", peer, *bindings.values()))
            assert team.post("/exchange/preview").status_code == 405
        assert before == http.get("/v1/accounts/publisher").json()
        assert http.get("/v1/reconcile").json()["drift"] == []
    with TestClient(create_app(str(tmp_path / "regular.db"))) as team:
        assert team.get("/exchange/preview").status_code == 404
    with pytest.raises(ValueError, match="loopback"):
        create_app(str(tmp_path / "denied.db"), exchange_preview=projection)


def test_native_core_roles_through_team_and_shared_model(tmp_path):
    root, url, model = (os.environ.get(k) for k in ("HANEKA_TEST_CORE_ROOT", "HANEKA_TEST_SHARED_URL", "HANEKA_TEST_SHARED_MODEL"))
    if not (root and url and model):
        pytest.skip("set HANEKA_TEST_CORE_ROOT and HANEKA_TEST_SHARED_URL/MODEL for actual Haneka Agent inference")
    with httpx.Client(trust_env=False, timeout=5) as http:
        endpoint = select_model(http, None, ModelEndpoint.from_url(url, model, "server"))
    runner = NativeCoreRunner(Path(root), endpoint)
    with TestClient(create_app(str(tmp_path / "team.db"))) as team:
        def post(url, **body):
            response = team.post(url, json=body)
            response.raise_for_status()
            return response.json()

        group = post("/groups", name="自研内核隔离验收", mode="default_silent")["group_id"]
        for role, expected in (("writer", "TEAM-WRITER-314"), ("reviewer", "TEAM-REVIEWER-726")):
            aid = "pilot-" + role
            post(f"/groups/{group}/members", name=aid, kind="agent")
            post("/gateway/agents", agent_id=aid, endpoint="", token=secrets.token_hex(16))
            delegate = post("/gateway/delegate", agent_id=aid, group_id=group, botteam_task_id=role,
                            prompt=f"只回复这段字面文本，不加任何符号：{expected}")
            outcome = run_pending(team, "", aid, delegate["a2a_task_id"],
                                  lambda text, role=role: runner.run(text, role=f"只读测试角色：{role}。"))
            assert outcome == "completed"
        messages = team.get(f"/groups/{group}/messages").json()
        assert [(m["sender"], m["text"]) for m in messages] == [
            ("pilot-writer", "TEAM-WRITER-314"), ("pilot-reviewer", "TEAM-REVIEWER-726")]
