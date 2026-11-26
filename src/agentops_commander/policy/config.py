"""Typed view of ``config/policy.yaml``."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict

from agentops_commander.config import load_yaml


class Thresholds(BaseModel):
    warn: float
    critical: float


class Limits(BaseModel):
    max_steps: int
    max_tool_calls: int
    max_investigation_rounds: int
    loop_repeat_threshold: int
    deadline_seconds: int
    max_cost_usd: float
    max_total_retries: int


class Verification(BaseModel):
    settle_seconds: int
    window_minutes: int


class PolicyConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    risk_matrix: dict[str, dict[int, str]]
    remediation_tools: list[str]
    decision_by_risk: dict[str, str]
    approval_ttl_seconds: dict[str, int]
    severity_thresholds: dict[str, Thresholds]
    severity_matrix: dict[str, dict[int, str]]
    verification: Verification
    limits: Limits

    @classmethod
    def from_file(cls, path: Path) -> PolicyConfig:
        return cls.model_validate(load_yaml(path))

    def thresholds_dict(self) -> dict[str, dict[str, float]]:
        return {k: v.model_dump() for k, v in self.severity_thresholds.items()}
