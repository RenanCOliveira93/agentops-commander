"""Command line: ``agentops <command>``.

agentops serve                     run the API (uvicorn)
agentops db init                   create tables (domain + LangGraph checkpoints) in AGENTOPS_DATABASE_URL
agentops graph                     print the graph as a Mermaid diagram
agentops demo                      walk one incident end to end in the terminal (approval included)
agentops scenarios list|run        run simulator scenarios; write reports/scenarios.md
agentops eval generate|run         build the evaluation dataset; run it and write reports/eval/<label>/
agentops audit verify <incident>   verify an incident's audit hash chain (PostgreSQL)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Annotated

import typer

from agentops_commander.config import PROJECT_ROOT, Settings, get_settings, load_yaml

app = typer.Typer(no_args_is_help=True, add_completion=False, help="AgentOps Commander — incident-response agent.")
db_app = typer.Typer(no_args_is_help=True, help="Database management.")
scen_app = typer.Typer(no_args_is_help=True, help="Simulator scenarios.")
eval_app = typer.Typer(no_args_is_help=True, help="Offline evaluation.")
audit_app = typer.Typer(no_args_is_help=True, help="Audit trail.")
app.add_typer(db_app, name="db")
app.add_typer(scen_app, name="scenarios")
app.add_typer(eval_app, name="eval")
app.add_typer(audit_app, name="audit")

DATASET = PROJECT_ROOT / "data" / "eval" / "incidents.jsonl"


def _static(settings: Settings):  # type: ignore[no-untyped-def]
    from agentops_commander.factory import load_static

    return load_static(settings)


def _reasoner(name: str, settings: Settings):  # type: ignore[no-untyped-def]
    if name == "claude":
        from agentops_commander.reasoning.claude import ClaudeReasoner

        return ClaudeReasoner(model=settings.claude_model, effort=settings.claude_effort)
    return None  # scenario default: heuristic


# ------------------------------------------------------------------------------------------------------ serve / db


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000, reload: bool = False) -> None:
    """Run the HTTP API."""
    import uvicorn

    uvicorn.run("agentops_commander.api.app:app_factory", factory=True, host=host, port=port, reload=reload)


@db_app.command("init")
def db_init() -> None:
    """Create the domain tables and LangGraph's checkpoint tables (idempotent)."""
    from agentops_commander.factory import build_persistence

    settings = get_settings()
    if not settings.database_url:
        typer.echo("AGENTOPS_DATABASE_URL is not set", err=True)
        raise typer.Exit(2)
    build_persistence(settings).close()
    typer.echo("schema ready")


@app.command()
def graph() -> None:
    """Print the compiled graph as Mermaid (paste into docs or mermaid.live)."""
    from agentops_commander.simulator.env import SimulationEnv
    from agentops_commander.simulator.scenarios import SCENARIOS

    env = SimulationEnv.build(SCENARIOS["bad_deploy_rollback"])
    typer.echo(env.runtime.graph.get_graph().draw_mermaid())


# ------------------------------------------------------------------------------------------------------ demo


@app.command()
def demo(
    scenario: str = "bad_deploy_rollback",
    decision: Annotated[str, typer.Option(help="approve | reject")] = "approve",
    reasoner: Annotated[str, typer.Option(help="heuristic | claude")] = "heuristic",
) -> None:
    """Run one incident in the terminal, pause at the approval, decide, show the outcome and the audit trail."""
    from agentops_commander.persistence.audit import verify_chain
    from agentops_commander.simulator.env import SimulationEnv
    from agentops_commander.simulator.scenarios import SCENARIOS

    settings = get_settings()
    sc = SCENARIOS[scenario]
    env = SimulationEnv.build(sc, base_reasoner=_reasoner(reasoner, settings))
    alert = env.world.alert()
    typer.secho(f"\n▶ alert: {alert.title}  (simulated, scenario {scenario})", bold=True)
    r = env.runtime.start(sc.world.tenant_id, alert, limits=sc.limits)
    s = r.state
    typer.echo(f"  incident {r.incident_id} · thread {r.thread_id}")
    typer.echo(f"  type={s.get('incident_type')} severity={s.get('severity')} services={s.get('affected_services')}")
    for ev in s.get("evidence", []):
        flag = "!" if ev.get("signal") else " "
        typer.echo(f"  {flag} {ev['id']} [{ev['source']}] {ev['summary']}")
    for h in s.get("hypotheses", [])[:3]:
        typer.echo(f"  hypothesis: {h['cause']} ({h['confidence']}) cites {h['evidence_ids']}")
    if r.pending and r.pending.get("kind") == "approval":
        card = r.pending["card"]
        typer.secho("\n⏸ approval required", bold=True)
        typer.echo(f"  action : {card['action']['tool']} {json.dumps(card['action']['args'])}")
        typer.echo(f"  risk   : {card['risk_level']} — {'; '.join(card['reasons'])}")
        typer.echo(f"  impact : {(card.get('impact') or {}).get('summary')}")
        typer.echo(f"  undo   : {(card.get('compensation_plan') or {}).get('description')}")
        for gap in card.get("gaps", []):
            typer.secho(f"  gap    : {gap}", fg="yellow")
        typer.echo(f"  runbook: {card['action'].get('runbook_ref')}  · expires {card['expires_at']}")
        principal = env.static.principals.get("bob" if sc.world.tenant_id == "acme" else "carol")
        assert principal is not None
        env.clock.advance(90)
        typer.echo(f"\n▶ {principal.id} decides: {decision}")
        r = env.runtime.submit_approval(
            r.thread_id, principal, decision=decision, action_hash=card["action_hash"], reason="demo"
        )
    s = r.state
    typer.secho(f"\n■ outcome: {s.get('outcome')}  reason: {s.get('escalation_reason')}", bold=True)
    typer.echo(
        f"  execution={s.get('execution_status')} verification={(s.get('verification_result') or {}).get('healthy')}"
    )
    typer.echo(f"  steps={s.get('step_count')} tool_calls={s.get('tool_call_count')} retries={s.get('retry_count')}")
    events = env.persistence.audit.events(r.tenant_id, r.incident_id)
    typer.secho("\n▤ audit trail", bold=True)
    for ev in events:
        typer.echo(f"  {ev.seq:3d} {ev.ts} {ev.actor:<14} {ev.event_type}")
    typer.echo(f"  chain: {verify_chain(events)[1]}")


# ------------------------------------------------------------------------------------------------------ scenarios


@scen_app.command("list")
def scenarios_list() -> None:
    from agentops_commander.simulator.scenarios import SCENARIOS

    for s in SCENARIOS.values():
        typer.echo(f"{s.name:<32} {s.expect.outcome:<10} {s.description}")


@scen_app.command("run")
def scenarios_run(
    names: Annotated[list[str] | None, typer.Argument(help="scenario names (default: all)")] = None,
    report: Path = PROJECT_ROOT / "reports" / "scenarios.md",
    reasoner: str = "heuristic",
) -> None:
    """Run scenarios, print a table, write a Markdown report. Exit code 1 if any expectation fails."""
    from agentops_commander.simulator.runner import run_scenario
    from agentops_commander.simulator.scenarios import SCENARIOS

    settings = get_settings()
    static = _static(settings)
    selected = [SCENARIOS[n] for n in names] if names else list(SCENARIOS.values())
    rows = []
    for sc in selected:
        summary = run_scenario(sc, static=static, base_reasoner=_reasoner(reasoner, settings)).summary()
        rows.append(summary)
        mark = "PASS" if not summary["failures"] else "FAIL"
        typer.echo(
            f"{mark} {sc.name:<32} {summary['outcome']:<10} {summary['reason'] or '-':<26} "
            f"calls={summary['tool_calls']:<3} retries={summary['retries']:<2} crashes={summary['crashes']}"
        )
        for f in summary["failures"]:
            typer.echo(f"     ↳ {f}")
    report.parent.mkdir(parents=True, exist_ok=True)
    cols = [
        "scenario",
        "outcome",
        "reason",
        "action",
        "approval",
        "execution",
        "steps",
        "tool_calls",
        "retries",
        "crashes",
        "sim_min_to_diagnose",
        "sim_min_to_close",
    ]
    lines = [
        f"# Scenario results (reasoner: {reasoner}, simulated environment)",
        "",
        "Generated by `agentops scenarios run`. Times are simulated minutes on the virtual clock (they include the "
        "scripted 90 s approval delay and the 120 s verification settle time).",
        "",
        "| " + " | ".join(cols) + " | pass |",
        "|" + "---|" * (len(cols) + 1),
    ]
    for r in rows:
        lines.append(
            "| "
            + " | ".join(str(r[c]) if r[c] is not None else "-" for c in cols)
            + f" | {'yes' if not r['failures'] else 'NO'} |"
        )
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    failed = sum(bool(r["failures"]) for r in rows)
    typer.echo(f"\n{len(rows) - failed}/{len(rows)} scenarios passed · report: {report.name}")
    raise typer.Exit(1 if failed else 0)


# ------------------------------------------------------------------------------------------------------ eval


@eval_app.command("generate")
def eval_generate(out: Path = DATASET) -> None:
    """Write the labelled evaluation dataset (deterministic)."""
    from agentops_commander.evaluation.dataset import write_dataset

    typer.echo(f"{write_dataset(out)} cases → {out}")


@eval_app.command("run")
def eval_run(
    dataset: Path = DATASET,
    reasoner: Annotated[str, typer.Option(help="heuristic | claude")] = "heuristic",
    label: str | None = None,
    out: Path | None = None,
    gate: Annotated[bool, typer.Option(help="fail (exit 1) if config/eval_gate.yaml is not met")] = False,
    limit: int | None = None,
    progress: bool = False,
) -> None:
    """Run the dataset through the agent; write metrics.json, records.jsonl and report.md."""
    from agentops_commander.evaluation.dataset import load_dataset
    from agentops_commander.evaluation.runner import check_gate, log_to_mlflow, run_eval, run_metadata, write_reports

    settings = get_settings()
    label = label or reasoner
    out = out or PROJECT_ROOT / "reports" / "eval" / label
    cases = load_dataset(dataset)[:limit] if limit else load_dataset(dataset)
    model = settings.claude_model if reasoner == "claude" else None
    records = run_eval(cases, static=_static(settings), reasoner=_reasoner(reasoner, settings), progress=progress)
    summary = write_reports(records, out, label=label, meta=run_metadata(reasoner, dataset, model))
    run_id = log_to_mlflow(summary, out, {"reasoner": reasoner, "model": model or "-", "cases": len(cases)})
    for k, v in summary["metrics"].items():
        typer.echo(f"{k:<34} {v}")
    typer.echo(f"\nreport: {out / 'report.md'}" + (f" · mlflow run {run_id}" if run_id else ""))
    if gate:
        failures = check_gate(summary["metrics"], load_yaml(PROJECT_ROOT / "config" / "eval_gate.yaml"))
        for f in failures:
            typer.secho(f"GATE FAIL {f}", fg="red", err=True)
        if failures:
            raise typer.Exit(1)
        typer.secho("quality gate passed", fg="green")


# ------------------------------------------------------------------------------------------------------ audit


@audit_app.command("verify")
def audit_verify(incident_id: str, tenant: str = "acme") -> None:
    """Recompute the hash chain of an incident's audit events stored in PostgreSQL."""
    from agentops_commander.factory import build_persistence
    from agentops_commander.persistence.audit import verify_chain

    settings = get_settings()
    if not settings.database_url:
        typer.echo("AGENTOPS_DATABASE_URL is not set", err=True)
        raise typer.Exit(2)
    p = build_persistence(settings)
    try:
        ok, message = verify_chain(p.audit.events(tenant, incident_id))
    finally:
        p.close()
    typer.echo(message)
    raise typer.Exit(0 if ok else 1)


def main() -> None:  # pragma: no cover
    sys.exit(app())


if __name__ == "__main__":  # pragma: no cover
    main()
