import pytest
from pydantic import ValidationError

from agentops_commander.tools.base import call_fingerprint, derive_idempotency_key, has_permission
from agentops_commander.tools.catalog import READ_TOOLS, TOOL_SPECS, WRITE_TOOLS

KEY = "idk-" + "a" * 40

VALID = {
    "query_metrics": {"service": "checkout-api", "metric": "http_5xx_rate"},
    "search_logs": {"service": "checkout-api", "query": "error timeout", "level": "warn"},
    "get_recent_deployments": {"service": "checkout-api"},
    "retrieve_runbook": {"query": "api errors after deploy"},
    "query_camera_health": {"camera_id": "cam-dock-01"},
    "restart_service": {"service": "order-worker", "reason": "consumer stuck for 10 minutes", "idempotency_key": KEY},
    "rollback_deployment": {
        "service": "checkout-api",
        "to_version": "v2.13.2",
        "reason": "bad release v2.14.0",
        "idempotency_key": KEY,
    },
    "create_ticket": {
        "title": "sev2 checkout",
        "description": "d",
        "severity": "sev2",
        "service": "checkout-api",
        "idempotency_key": KEY,
    },
    "notify_on_call": {
        "team": "payments-sre",
        "severity": "sev2",
        "summary": "s",
        "incident_id": "inc-1",
        "idempotency_key": KEY,
    },
}
INVALID = {
    "query_metrics": {"service": "checkout-api", "metric": "cpu"},  # not an allowed metric
    "search_logs": {"service": "checkout-api", "query": "a|b;rm -rf"},  # regex/shell characters rejected
    "get_recent_deployments": {"service": "Checkout API"},  # invalid service name
    "retrieve_runbook": {"query": ""},
    "query_camera_health": {"camera_id": "camera-1"},
    "restart_service": {"service": "order-worker", "reason": "short", "idempotency_key": KEY},
    "rollback_deployment": {
        "service": "checkout-api",
        "to_version": "latest",
        "reason": "bad release v2.14.0",
        "idempotency_key": KEY,
    },
    "create_ticket": {
        "title": "t",
        "description": "d",
        "severity": "p1",
        "service": "checkout-api",
        "idempotency_key": KEY,
    },
    "notify_on_call": {"team": "payments-sre", "severity": "sev2", "summary": "s", "incident_id": "inc-1"},
}


def test_catalog_has_the_nine_tools():
    assert set(TOOL_SPECS) == set(VALID)
    assert {"restart_service", "rollback_deployment", "create_ticket", "notify_on_call"} == WRITE_TOOLS
    assert READ_TOOLS.isdisjoint(WRITE_TOOLS)


@pytest.mark.parametrize("tool", sorted(VALID))
def test_valid_inputs_accepted(tool):
    TOOL_SPECS[tool].input_model.model_validate(VALID[tool])


@pytest.mark.parametrize("tool", sorted(INVALID))
def test_invalid_inputs_rejected(tool):
    with pytest.raises(ValidationError):
        TOOL_SPECS[tool].input_model.model_validate(INVALID[tool])


@pytest.mark.parametrize("tool", sorted(VALID))
def test_extra_arguments_forbidden(tool):
    with pytest.raises(ValidationError):
        TOOL_SPECS[tool].input_model.model_validate({**VALID[tool], "sudo": True})


@pytest.mark.parametrize("tool", sorted(WRITE_TOOLS))
def test_write_tools_require_idempotency_key(tool):
    spec = TOOL_SPECS[tool]
    assert spec.requires_idempotency_key and spec.retry_profile == "write"
    args = {k: v for k, v in VALID[tool].items() if k != "idempotency_key"}
    with pytest.raises(ValidationError):
        spec.input_model.model_validate(args)


def test_idempotency_key_is_derived_and_stable():
    a = derive_idempotency_key("acme", "inc-1", "restart_service", {"service": "x", "reason": "r" * 10})
    b = derive_idempotency_key("acme", "inc-1", "restart_service", {"reason": "r" * 10, "service": "x"})
    c = derive_idempotency_key("acme", "inc-2", "restart_service", {"service": "x", "reason": "r" * 10})
    assert a == b != c and a.startswith("idk-")


def test_fingerprint_ignores_key_and_order():
    assert call_fingerprint("t", {"a": 1, "b": 2, "idempotency_key": "x"}) == call_fingerprint("t", {"b": 2, "a": 1})


def test_service_scoped_permissions():
    assert has_permission(["service:restart"], "service:restart", "order-worker")
    assert has_permission(["service:restart:order-worker"], "service:restart", "order-worker")
    assert not has_permission(["service:restart:order-worker"], "service:restart", "checkout-api")
    assert not has_permission([], "service:restart", None)
