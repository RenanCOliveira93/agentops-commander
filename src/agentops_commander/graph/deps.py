"""``AgentDeps``: everything a node needs besides the state, built once and passed to every node.

Nodes receive ``deps`` explicitly (``functools.partial`` in builder.py) instead of importing globals, so tests can
build a graph with in-memory stores, a virtual clock and a fake reasoner.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agentops_commander.clock import Clock, iso
from agentops_commander.config import ServiceCatalog, TenantInfo
from agentops_commander.persistence.approvals import ApprovalStore
from agentops_commander.persistence.audit import AuditLog
from agentops_commander.persistence.incidents import IncidentIndex
from agentops_commander.policy.config import PolicyConfig
from agentops_commander.policy.engine import PolicyEngine
from agentops_commander.rag.retriever import RunbookRetriever
from agentops_commander.reasoning.base import Reasoner
from agentops_commander.security import PrincipalRegistry
from agentops_commander.tools.executor import ToolContext, ToolExecutor
from agentops_commander.tools.redaction import Redactor


@dataclass
class AgentDeps:
    catalog: ServiceCatalog
    policy_cfg: PolicyConfig
    policy: PolicyEngine
    tools: ToolExecutor
    reasoner: Reasoner
    retriever: RunbookRetriever
    audit: AuditLog
    approvals: ApprovalStore
    incidents: IncidentIndex
    principals: PrincipalRegistry
    clock: Clock
    redactor: Redactor
    max_structured_retries: int = 2

    def tenant(self, state: dict[str, Any]) -> TenantInfo:
        return self.catalog.tenant(state["tenant_id"])

    def now_iso(self) -> str:
        return iso(self.clock.now())

    def tool_context(self, state: dict[str, Any], node: str) -> ToolContext:
        """Executor context with the agent permissions of the incident's tenant (never the caller's)."""
        return ToolContext.from_state(state, node, self.tenant(state).agent_permissions)

    def audit_event(
        self, state: dict[str, Any], key: str, event_type: str, payload: dict[str, Any], actor: str = "agent"
    ) -> None:
        """Append an audit event whose id is ``<incident>:<event_type>:<key>`` (idempotent on node re-runs)."""
        self.audit.append(
            tenant_id=state["tenant_id"],
            incident_id=state["incident_id"],
            event_id=f"{state['incident_id']}:{event_type}:{key}",
            event_type=event_type,
            actor=actor,
            at=self.clock.now(),
            payload=self.redactor.value(payload),
        )
