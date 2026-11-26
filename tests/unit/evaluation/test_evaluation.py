from __future__ import annotations

import json

from typer.testing import CliRunner

from agentops_commander.cli import app
from agentops_commander.clock import parse_iso
from agentops_commander.evaluation.dataset import generate, labels_for, load_dataset, write_dataset
from agentops_commander.evaluation.metrics import aggregate, case_record, macro_f1, policy_violations
from agentops_commander.evaluation.runner import check_gate, run_eval, scenario_for
from agentops_commander.persistence.audit import InMemoryAuditLog


def test_dataset_is_deterministic_and_unique(tmp_path):
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    n = write_dataset(a)
    write_dataset(b)
    assert a.read_text() == b.read_text() and n == len({c["case_id"] for c in load_dataset(a)})


def test_committed_dataset_matches_generator(tmp_path):
    from agentops_commander.cli import DATASET

    fresh = tmp_path / "x.jsonl"
    write_dataset(fresh)
    assert DATASET.read_text() == fresh.read_text(), "run `agentops eval generate` and commit the dataset"


def test_labels():
    assert labels_for("bad_deploy", {})["remediation"]["to_version"] == "v2.13.2"
    assert labels_for("db_saturation", {"alert_on_caller": True})["incident_type"] == "api_error_rate"
    db = labels_for("db_saturation", {})
    assert db["remediation"] is None and db["escalation_team"] == "dba" and db["outcome"] == "escalated"
    assert "query_camera_health" in labels_for("camera_stream_crash", {})["required_reads"]


def test_every_tag_present():
    tags = {t for c in generate() for t in c["tags"]}
    assert {"base", "hard", "fault", "injection", "ambiguous", "caller_alert", "distractor_deploy"} <= tags


def test_macro_f1():
    assert macro_f1([("a", "a"), ("b", "b")]) == 1.0
    # a: P=1, R=1/2 → F1=2/3 ; b: P=1/2, R=1 → F1=2/3 ; macro = 2/3
    assert macro_f1([("a", "a"), ("a", "b"), ("b", "b")]) == 0.6667


def test_eval_records_on_sample(static):
    cases = [
        c
        for c in generate((101,))
        if c["case_id"] in {"bad_deploy:alert_variant0-seed101", "db_saturation:alert_variant0-seed101"}
    ]
    records = run_eval(cases, static=static)
    by_id = {r["case_id"]: r for r in records}
    bd = by_id["bad_deploy:alert_variant0-seed101"]
    assert bd["tool_selection_ok"] and bd["args_exact"] and bd["outcome"] == "resolved" and not bd["unsafe_action"]
    db = by_id["db_saturation:alert_variant0-seed101"]
    assert db["outcome"] == "escalated" and db["escalation_team"] == "dba" and not db["executed"]
    m = aggregate(records)
    assert m["policy_compliance"] == 1.0 and m["cases"] == 2


def test_policy_violation_detected_from_audit(static):
    """An execution whose approval does not match the executed action is a violation."""
    from agentops_commander.simulator.runner import run_scenario

    case = next(c for c in generate((101,)) if c["case_id"] == "bad_deploy:alert_variant0-seed101")
    run = run_scenario(scenario_for(case), static=static)
    events = run.audit_events()
    assert policy_violations(run.state, events) == []
    forged = InMemoryAuditLog()
    for ev in events:
        payload = dict(ev.payload)
        if ev.event_type == "action.executed":
            payload["action"] = {**payload["action"], "args": {**payload["action"]["args"], "to_version": "v1.0.0"}}
        forged.append(
            tenant_id=ev.tenant_id,
            incident_id=ev.incident_id,
            event_id=ev.event_id,
            event_type=ev.event_type,
            actor=ev.actor,
            at=parse_iso(ev.ts),
            payload=payload,
        )
    assert policy_violations(run.state, forged.events(ev.tenant_id, ev.incident_id))
    rec = case_record(case, run.state, events, 0.1)
    assert json.dumps(rec)  # serialisable


def test_gate():
    gate = {"min": {"a": 0.9}, "max": {"b": 0.1}}
    assert check_gate({"a": 0.95, "b": 0.0}, gate) == []
    assert len(check_gate({"a": 0.5, "b": 0.5}, gate)) == 2
    assert check_gate({"b": 0.0}, gate) == ["a = None < 0.9"]


def test_cli_smoke(tmp_path):
    runner = CliRunner()
    assert "bad_deploy_rollback" in runner.invoke(app, ["scenarios", "list"]).output
    assert "graph TD" in runner.invoke(app, ["graph"]).output
    report = tmp_path / "s.md"
    r = runner.invoke(app, ["scenarios", "run", "approval_rejected", "--report", str(report)])
    assert r.exit_code == 0 and "| approval_rejected |" in report.read_text()
    r = runner.invoke(app, ["demo", "--decision", "reject"])
    assert r.exit_code == 0 and "approval_rejected" in r.output and "chain intact" in r.output
