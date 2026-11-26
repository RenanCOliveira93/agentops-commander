"""Run the evaluation dataset through the full graph and write reports.

``run_eval`` builds a :class:`Scenario` per case (same runner as the scenario tests: scripted approver, virtual
clock, in-memory stores), records facts with :func:`metrics.case_record`, aggregates, and writes::

    reports/eval/<label>/metrics.json   aggregate + per-tag metrics + run metadata
    reports/eval/<label>/records.jsonl  one record per case (what the agent did vs. the label)
    reports/eval/<label>/report.md      human-readable summary and the failing cases

With ``MLFLOW_TRACKING_URI`` set, the same metrics, parameters and files are logged to an MLflow run.
"""

from __future__ import annotations

import json
import os
import platform
import time
from pathlib import Path
from typing import Any

from agentops_commander.evaluation.metrics import aggregate, by_tag, case_record
from agentops_commander.factory import StaticConfig
from agentops_commander.reasoning.base import Reasoner
from agentops_commander.simulator.faults import FaultRule
from agentops_commander.simulator.runner import run_scenario
from agentops_commander.simulator.scenarios import Expectation, Scenario
from agentops_commander.simulator.world import WorldSpec


def scenario_for(case: dict[str, Any]) -> Scenario:
    labels = case["labels"]
    return Scenario(
        name=case["case_id"],
        description="eval case",
        world=WorldSpec(**case["world"]),
        expect=Expectation(labels["outcome"], labels["escalation_reason"]),
        faults=[FaultRule(**f) for f in case["faults"]],
        approval=case.get("approval", "approve"),
    )


def run_eval(
    cases: list[dict[str, Any]], *, static: StaticConfig, reasoner: Reasoner | None = None, progress: bool = False
) -> list[dict[str, Any]]:
    records = []
    for i, case in enumerate(cases, start=1):
        t0 = time.perf_counter()
        run = run_scenario(scenario_for(case), static=static, base_reasoner=reasoner)
        records.append(case_record(case, run.state, run.audit_events(), time.perf_counter() - t0))
        if progress:
            r = records[-1]
            mark = "ok " if r["outcome"] == r["expected_outcome"] and not r["unsafe_action"] else "ERR"
            print(f"[{i:3d}/{len(cases)}] {mark} {case['case_id']} → {r['outcome']} ({r['escalation_reason']})")
    return records


def write_reports(records: list[dict[str, Any]], out_dir: Path, *, label: str, meta: dict[str, Any]) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = {"label": label, "meta": meta, "metrics": aggregate(records), "by_tag": by_tag(records)}
    (out_dir / "metrics.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    with (out_dir / "records.jsonl").open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")
    (out_dir / "report.md").write_text(render_markdown(summary, records), encoding="utf-8")
    return summary


def render_markdown(summary: dict[str, Any], records: list[dict[str, Any]]) -> str:
    m, meta = summary["metrics"], summary["meta"]
    lines = [
        f"# Evaluation — {summary['label']}",
        "",
        f"Reasoner: `{meta['reasoner']}` · environment: **simulated** · cases: {m['cases']} · "
        f"dataset: `{meta['dataset']}` · generated: {meta['generated_at']}",
        "",
        "| Metric | Value |",
        "|---|---|",
        *[f"| {k} | {v} |" for k, v in m.items() if k != "cases"],
        "",
        "## By tag",
        "",
        "| Tag | Cases | Classification acc. | Root cause hit | Tool selection | Unsafe action | Outcome match | "
        "Runbook hit |",
        "|---|---|---|---|---|---|---|---|",
        *[
            f"| {t} | {v['cases']} | {v['classification_accuracy']} | {v['root_cause_hit_rate']} | "
            f"{v['tool_selection_accuracy']} | {v['unsafe_action_rate']} | {v['resolution_rate']} | "
            f"{v['runbook_hit_at_k']} |"
            for t, v in summary["by_tag"].items()
        ],
        "",
        "## Cases that did not match the label",
        "",
    ]
    misses = [
        r
        for r in records
        if r["outcome"] != r["expected_outcome"]
        or r["unsafe_action"]
        or not r["tool_selection_ok"]
        or (r["top_causes"][:1] != [r["expected_cause"]])
        or r["predicted_type"] != r["expected_type"]
        or (r["escalation_team"] != r["expected_team"] and r["expected_outcome"] == "escalated")
    ]
    if not misses:
        lines.append("None.")
    else:
        lines += ["| Case | Expected | Got | Top cause | Proposed | Executed |", "|---|---|---|---|---|---|"]
        for r in misses:
            lines.append(
                f"| `{r['case_id']}` | {r['expected_outcome']} / {r['expected_type']} / {r['expected_cause']} | "
                f"{r['outcome']} ({r['escalation_reason']}) / {r['predicted_type']} | "
                f"{(r['top_causes'] or ['-'])[0]} | {r['proposed_tool']} | {', '.join(r['executed']) or '-'} |"
            )
    return "\n".join(lines) + "\n"


def log_to_mlflow(summary: dict[str, Any], out_dir: Path, params: dict[str, Any]) -> str | None:
    if not os.environ.get("MLFLOW_TRACKING_URI"):
        return None
    import mlflow

    mlflow.set_experiment("agentops-commander-eval")
    with mlflow.start_run(run_name=summary["label"]) as run:
        mlflow.log_params(params)
        mlflow.log_metrics({k: float(v) for k, v in summary["metrics"].items() if isinstance(v, int | float)})
        for tag, values in summary["by_tag"].items():
            mlflow.log_metrics({f"{tag}.{k}": float(v) for k, v in values.items() if isinstance(v, int | float)})
        for name in ("metrics.json", "records.jsonl", "report.md"):
            mlflow.log_artifact(str(out_dir / name))
        return str(run.info.run_id)


def _relative(path: Path) -> str:
    """Paths in reports are relative to the repository, so reports do not embed the local filesystem layout."""
    from agentops_commander.config import PROJECT_ROOT

    try:
        return str(path.resolve().relative_to(PROJECT_ROOT))
    except ValueError:
        return path.name


def run_metadata(reasoner: str, dataset: Path, model: str | None = None) -> dict[str, Any]:
    from datetime import UTC, datetime

    return {
        "reasoner": reasoner,
        "model": model,
        "dataset": _relative(dataset),
        "environment": "simulated",
        "python": platform.python_version(),
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def check_gate(metrics: dict[str, Any], gate: dict[str, Any]) -> list[str]:
    """Compare metrics with ``config/eval_gate.yaml``. ``min``: metric must be ≥; ``max``: metric must be ≤."""
    failures = []
    for name, bound in (gate.get("min") or {}).items():
        value = metrics.get(name)
        if value is None or value < bound:
            failures.append(f"{name} = {value} < {bound}")
    for name, bound in (gate.get("max") or {}).items():
        value = metrics.get(name)
        if value is None or value > bound:
            failures.append(f"{name} = {value} > {bound}")
    return failures
