"""``PolicyEngine.evaluate``: decide whether a proposed remediation may run, needs approval, or is denied.

Every rule is a small method returning ``None`` (pass) or a reason (deny). The rules run in the documented order and
the first denial wins. No rule reads anything the reasoner wrote except the proposed tool/args/runbook_ref, and those
are exactly what is being checked. Reference: docs/risk-matrix.md §2.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from agentops_commander.config import TenantInfo
from agentops_commander.domain import CompensationPlan, ImpactAssessment, PolicyDecision, PolicyVerdict, RiskLevel
from agentops_commander.policy.config import PolicyConfig
from agentops_commander.tools.base import derive_idempotency_key, has_permission
from agentops_commander.tools.catalog import TOOL_SPECS


class PolicyEngine:
    def __init__(self, cfg: PolicyConfig) -> None:
        self.cfg = cfg

    def evaluate(
        self,
        *,
        action: dict[str, Any],
        tenant: TenantInfo,
        incident_id: str,
        affected_services: list[str],
        runbook_hits: list[dict[str, Any]],
        executed_remediations: list[dict[str, Any]],
        current_versions: dict[str, str],
    ) -> PolicyDecision:
        tool = str(action.get("tool", ""))
        args = dict(action.get("args") or {})
        # Non-string targets become "" and fail R-TENANT-SCOPE (no service is named "").
        target: str = args["service"] if isinstance(args.get("service"), str) else ""
        rules: list[str] = []

        checks = [
            ("R-KNOWN-TOOL", lambda: self._known_tool(tool)),
            ("R-TENANT-SCOPE", lambda: self._tenant_scope(tenant, target)),
            ("R-TARGET-SCOPE", lambda: self._target_scope(tenant, target, affected_services)),
            ("R-GROUNDING", lambda: self._grounding(tool, action.get("runbook_ref"), runbook_hits)),
            ("R-ONE-REMEDIATION", lambda: self._one_remediation(executed_remediations)),
            ("R-FREEZE", lambda: self._freeze(tenant)),
            ("R-RBAC", lambda: self._rbac(tenant, tool, target)),
            ("R-ARGS", lambda: self._args(tool, args, tenant.tenant_id, incident_id)),
        ]
        for rule_id, check in checks:
            rules.append(rule_id)
            reason = check()
            if reason:
                return PolicyDecision(
                    decision=PolicyVerdict.DENY,
                    risk_level=RiskLevel.CRITICAL,
                    requires_approval=False,
                    reasons=[reason],
                    rule_ids=rules,
                )

        svc = tenant.services[target]
        risk = RiskLevel(self.cfg.risk_matrix.get(tool, {}).get(svc.tier, "critical"))
        rules.append("R-RISK-MATRIX")
        verdict = PolicyVerdict(self.cfg.decision_by_risk[risk.value])
        reasons = [f"{tool} on tier-{svc.tier} service {target} is {risk.value} risk"]
        if verdict == PolicyVerdict.REQUIRE_APPROVAL:
            rules.append("R-APPROVAL")
            reasons.append("medium/high risk actions require a human approver")
        if verdict == PolicyVerdict.DENY:
            return PolicyDecision(
                decision=verdict, risk_level=risk, requires_approval=False, reasons=reasons, rule_ids=rules
            )
        rules.append("R-COMPENSATION")
        dependents = tenant.dependents_of(target)
        impact = ImpactAssessment(
            service=target,
            tier=svc.tier,
            dependents=dependents,
            summary=f"{target} (tier {svc.tier}, team {svc.team}); {len(dependents)} dependent service(s)"
            + (f": {', '.join(dependents)}" if dependents else ""),
        )
        return PolicyDecision(
            decision=verdict,
            risk_level=risk,
            requires_approval=verdict == PolicyVerdict.REQUIRE_APPROVAL,
            reasons=reasons,
            rule_ids=rules,
            impact=impact,
            compensation_plan=self._compensation(tool, args, current_versions),
            approval_ttl_seconds=self.cfg.approval_ttl_seconds.get(risk.value),
        )

    # ------------------------------------------------------------------------------------------------- rules

    def _known_tool(self, tool: str) -> str | None:
        if tool not in TOOL_SPECS:
            return f"unknown tool {tool!r}"
        if tool not in self.cfg.remediation_tools:
            return f"{tool} is not a remediation action"
        return None

    @staticmethod
    def _tenant_scope(tenant: TenantInfo, target: str) -> str | None:
        if target not in tenant.services:
            return f"target service {target!r} does not exist in tenant {tenant.tenant_id}"
        return None

    @staticmethod
    def _target_scope(tenant: TenantInfo, target: str, affected: list[str]) -> str | None:
        in_scope = set(affected)
        for name in affected:
            svc = tenant.service(name)
            if svc:
                in_scope.update(svc.depends_on)
        if target not in in_scope:
            return f"{target} is not an affected service or a direct dependency of one"
        return None

    @staticmethod
    def _grounding(tool: str, runbook_ref: Any, hits: list[dict[str, Any]]) -> str | None:
        retrieved = {h["chunk_id"]: h for h in hits}
        if not runbook_ref or runbook_ref not in retrieved:
            return f"action does not reference a retrieved runbook section (runbook_ref={runbook_ref!r})"
        if tool not in retrieved[runbook_ref]["allowed_actions"]:
            return f"runbook {retrieved[runbook_ref]['runbook_id']} does not allow {tool}"
        return None

    @staticmethod
    def _one_remediation(executed: list[dict[str, Any]]) -> str | None:
        if executed:
            return f"a remediation was already executed in this incident ({executed[0]['tool']})"
        return None

    @staticmethod
    def _freeze(tenant: TenantInfo) -> str | None:
        return f"tenant {tenant.tenant_id} is in a change freeze" if tenant.change_freeze else None

    @staticmethod
    def _rbac(tenant: TenantInfo, tool: str, target: str) -> str | None:
        perm = TOOL_SPECS[tool].permission
        if not has_permission(tenant.agent_permissions, perm, target):
            return f"agent service account lacks {perm} for {target}"
        return None

    @staticmethod
    def _args(tool: str, args: dict[str, Any], tenant_id: str, incident_id: str) -> str | None:
        spec = TOOL_SPECS[tool]
        candidate = dict(args)
        if spec.requires_idempotency_key:
            candidate["idempotency_key"] = derive_idempotency_key(tenant_id, incident_id, tool, args)
        try:
            spec.input_model.model_validate(candidate)
        except ValidationError as exc:
            return f"invalid arguments: {exc.errors()[0]['loc']} {exc.errors()[0]['msg']}"
        return None

    @staticmethod
    def _compensation(tool: str, args: dict[str, Any], versions: dict[str, str]) -> CompensationPlan:
        if tool == "rollback_deployment":
            service = args["service"]
            restore = versions.get(service)
            if restore and restore != args.get("to_version"):
                return CompensationPlan(
                    reversible=True,
                    tool="rollback_deployment",
                    args={
                        "service": service,
                        "to_version": restore,
                        "reason": f"compensation: restore {restore} after rollback did not recover {service}",
                    },
                    description=f"if {service} does not recover, redeploy {restore} (the version running now)",
                )
            return CompensationPlan(reversible=False, description="current version unknown; cannot plan a restore")
        return CompensationPlan(reversible=False, description=f"{tool} cannot be undone; escalate if it does not help")
