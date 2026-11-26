"""Deterministic severity: threshold level of the observed metric × service tier (docs/risk-matrix.md §3).

The reasoner never sets severity. If no metric is known, the level is ``warn`` for tier-1 services (be cautious with
revenue-critical systems) and ``ok`` otherwise.
"""

from __future__ import annotations

from agentops_commander.policy.config import PolicyConfig

ORDER = ["sev4", "sev3", "sev2", "sev1"]


def threshold_level(cfg: PolicyConfig, metric: str | None, value: float | None) -> str:
    if metric is None or value is None or metric not in cfg.severity_thresholds:
        return "unknown"
    t = cfg.severity_thresholds[metric]
    if value >= t.critical:
        return "critical"
    if value >= t.warn:
        return "warn"
    return "ok"


def compute_severity(cfg: PolicyConfig, metric: str | None, value: float | None, tier: int) -> str:
    level = threshold_level(cfg, metric, value)
    if level == "unknown":
        level = "warn" if tier == 1 else "ok"
    return cfg.severity_matrix[level][tier]


def max_severity(a: str | None, b: str | None) -> str:
    """The more severe of two values ("sev1" is the most severe)."""
    candidates = [s for s in (a, b) if s in ORDER]
    return max(candidates, key=ORDER.index) if candidates else "sev4"
