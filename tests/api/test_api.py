"""HTTP API: authentication, roles, tenant isolation, dedup, approval round trip, UI escaping and CSRF."""

from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient

from agentops_commander.api.app import create_app
from agentops_commander.api.service import IncidentService
from agentops_commander.config import Settings
from agentops_commander.factory import build_persistence

ALERTS, VIEWER, APPROVER = "demo-alerts-acme", "demo-viewer-acme", "demo-approver-acme"
GLOBEX = "demo-approver-globex"


@pytest.fixture
def service(static):
    settings = Settings(database_url="", redis_url="", api_workers=2)
    s = IncidentService(settings, static, build_persistence(settings, database_url=""))
    yield s
    s.close()


@pytest.fixture
def client(service):
    return TestClient(create_app(service.settings, service))


def h(key):
    return {"X-API-Key": key}


def run(client, service, name="bad_deploy_rollback", seed=None):
    url = f"/v1/simulator/scenarios/{name}" + (f"?seed={seed}" if seed is not None else "")
    r = client.post(url, headers=h(ALERTS))
    assert r.status_code == 202, r.text
    body = r.json()
    service.wait(body["incident_id"], "acme")
    return body


def test_health_and_metrics(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json()["persistence"] == "memory"
    assert "agentops_tool_calls_total" in client.get("/metrics").text


def test_auth_required(client):
    assert client.get("/v1/incidents").status_code == 401
    assert client.get("/v1/incidents", headers=h("wrong")).status_code == 401
    assert client.post("/v1/alerts", headers=h(VIEWER), json={}).status_code == 403


def test_basic_auth_password_is_the_key(client):
    token = base64.b64encode(f"anyone:{VIEWER}".encode()).decode()
    assert client.get("/v1/incidents", headers={"Authorization": f"Basic {token}"}).status_code == 200


def test_alert_intake_dedup(client, service):
    alert = {
        "source": "alertmanager",
        "dedup_key": "checkout-5xx-1",
        "title": "checkout-api 5xx above SLO",
        "description": "5xx ratio 14%",
        "service": "checkout-api",
        "metric": "http_5xx_rate",
        "value": 14.0,
        "labels": {"severity": "critical"},
        "fired_at": "2026-11-02T09:00:00Z",
    }
    first = client.post("/v1/alerts", headers=h(ALERTS), json=alert)
    assert first.status_code == 202 and first.json()["status"] == "accepted"
    service.wait(first.json()["incident_id"], "acme")
    second = client.post("/v1/alerts", headers=h(ALERTS), json=alert)
    assert second.status_code == 200 and second.json()["status"] == "duplicate"
    assert second.json()["incident_id"] == first.json()["incident_id"]


def test_alert_validation(client):
    r = client.post("/v1/alerts", headers=h(ALERTS), json={"title": "x", "unexpected": 1})
    assert r.status_code == 422


def test_approval_round_trip(client, service):
    inc = run(client, service)["incident_id"]
    detail = client.get(f"/v1/incidents/{inc}", headers=h(VIEWER)).json()
    assert detail["pending"]["kind"] == "approval"
    card = detail["pending"]["card"]
    assert card["action"]["tool"] == "rollback_deployment" and card["compensation_plan"]["reversible"]

    # a viewer cannot approve; the incident keeps waiting
    r = client.post(
        f"/v1/incidents/{inc}/approval",
        headers=h(VIEWER),
        json={"decision": "approve", "action_hash": card["action_hash"]},
    )
    assert r.status_code == 409 and "approver" in r.json()["detail"]

    r = client.post(
        f"/v1/incidents/{inc}/approval",
        headers=h(APPROVER),
        json={"decision": "approve", "action_hash": card["action_hash"], "reason": "matches the deploy"},
    )
    assert r.status_code == 200 and r.json()["outcome"] == "resolved"

    audit = client.get(f"/v1/incidents/{inc}/audit", headers=h(VIEWER)).json()
    assert audit["chain_valid"]
    decided = [ev for ev in audit["events"] if ev["event_type"] == "approval.decided"]
    assert decided[0]["actor"] == "human:bob" and decided[0]["payload"]["reason"] == "matches the deploy"
    assert client.get(f"/v1/incidents/{inc}/history", headers=h(VIEWER)).json()[0]["next"] == []


def test_wrong_hash_rejected(client, service):
    inc = run(client, service)["incident_id"]
    r = client.post(
        f"/v1/incidents/{inc}/approval", headers=h(APPROVER), json={"decision": "approve", "action_hash": "0" * 64}
    )
    assert r.status_code == 409


def test_tenant_isolation(client, service):
    inc = run(client, service)["incident_id"]
    for path in ("", "/audit", "/history"):
        assert client.get(f"/v1/incidents/{inc}{path}", headers=h(GLOBEX)).status_code == 404
    card = client.get(f"/v1/incidents/{inc}", headers=h(VIEWER)).json()["pending"]["card"]
    r = client.post(
        f"/v1/incidents/{inc}/approval",
        headers=h(GLOBEX),
        json={"decision": "approve", "action_hash": card["action_hash"]},
    )
    assert r.status_code == 404
    assert client.get("/v1/incidents", headers=h(GLOBEX)).json() == []
    assert (
        client.post("/v1/simulator/scenarios/bad_deploy_rollback", headers=h("demo-alerts-globex")).status_code == 404
    )


def test_missing_info_via_api(client, service):
    inc = run(client, service, "missing_service_info")["incident_id"]
    pending = client.get(f"/v1/incidents/{inc}", headers=h(VIEWER)).json()["pending"]
    assert pending["kind"] == "missing_info"
    r = client.post(f"/v1/incidents/{inc}/input", headers=h(VIEWER), json={"values": {"service": "checkout-api"}})
    assert r.status_code == 200 and r.json()["pending"]["kind"] == "approval"


def test_crash_is_recovered_by_supervisor(client, service):
    inc = run(client, service, "crash_resume")["incident_id"]
    detail = client.get(f"/v1/incidents/{inc}", headers=h(VIEWER)).json()
    assert detail["incident"]["status"] in ("awaiting_approval", "closed")


def test_ui_escapes_untrusted_text_and_requires_same_origin(client, service):
    alert = {
        "source": "alertmanager",
        "dedup_key": "xss-1",
        "title": "<script>alert(1)</script> checkout-api 5xx",
        "description": "d",
        "service": "checkout-api",
        "metric": "http_5xx_rate",
        "value": 14.0,
        "labels": {},
        "fired_at": "2026-11-02T09:00:00Z",
    }
    inc = client.post("/v1/alerts", headers=h(ALERTS), json=alert).json()["incident_id"]
    service.wait(inc, "acme")
    html = client.get(f"/ui/incidents/{inc}", headers=h(VIEWER)).text
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html
    assert "<script>alert(1)" not in client.get("/ui", headers=h(VIEWER)).text

    card = client.get(f"/v1/incidents/{inc}", headers=h(VIEWER)).json()["pending"]["card"]
    form = {"decision": "approve", "action_hash": card["action_hash"]}
    cross = client.post(
        f"/ui/incidents/{inc}/approval",
        headers={**h(APPROVER), "Origin": "https://evil.example"},
        data=form,
        follow_redirects=False,
    )
    assert cross.status_code == 403
    same = client.post(
        f"/ui/incidents/{inc}/approval",
        headers={**h(APPROVER), "Origin": "http://testserver"},
        data=form,
        follow_redirects=False,
    )
    assert same.status_code == 303


def test_simulator_endpoint_can_be_disabled(static):
    settings = Settings(database_url="", redis_url="", enable_simulator_api=False)
    s = IncidentService(settings, static, build_persistence(settings, database_url=""))
    try:
        c = TestClient(create_app(settings, s))
        assert c.post("/v1/simulator/scenarios/bad_deploy_rollback", headers=h(ALERTS)).status_code in (404, 405)
    finally:
        s.close()
