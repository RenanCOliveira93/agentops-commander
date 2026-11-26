"""Wiring: build stores, checkpointer, reasoner, executor and ``AgentDeps`` from settings.

Kept in one module so the composition of the system can be read top to bottom. Nothing here contains logic beyond
"pick the implementation for this environment".
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agentops_commander.clock import Clock
from agentops_commander.config import ServiceCatalog, Settings
from agentops_commander.graph.deps import AgentDeps
from agentops_commander.graph.runtime import GraphRuntime
from agentops_commander.persistence.approvals import ApprovalStore, InMemoryApprovalStore, PostgresApprovalStore
from agentops_commander.persistence.audit import AuditLog, InMemoryAuditLog, PostgresAuditLog
from agentops_commander.persistence.checkpointer import memory_checkpointer, postgres_checkpointer
from agentops_commander.persistence.idempotency import (
    IdempotencyStore,
    InMemoryIdempotencyStore,
    PostgresIdempotencyStore,
)
from agentops_commander.persistence.incidents import IncidentIndex, InMemoryIncidentIndex, PostgresIncidentIndex
from agentops_commander.persistence.locks import InMemoryRunLock, RedisRunLock, RunLock
from agentops_commander.policy.config import PolicyConfig
from agentops_commander.policy.engine import PolicyEngine
from agentops_commander.rag.retriever import RunbookRetriever
from agentops_commander.reasoning.base import Reasoner
from agentops_commander.reasoning.heuristic import HeuristicReasoner
from agentops_commander.security import PrincipalRegistry
from agentops_commander.tools.base import ToolBackend
from agentops_commander.tools.executor import ToolExecutor
from agentops_commander.tools.redaction import Redactor


@dataclass
class StaticConfig:
    catalog: ServiceCatalog
    policy_cfg: PolicyConfig
    principals: PrincipalRegistry
    retriever: RunbookRetriever


@dataclass
class Persistence:
    audit: AuditLog
    idempotency: IdempotencyStore
    approvals: ApprovalStore
    incidents: IncidentIndex
    checkpointer: Any
    lock: RunLock
    pool: Any = None

    def close(self) -> None:
        if self.pool is not None:
            self.pool.close()


def load_static(settings: Settings) -> StaticConfig:
    return StaticConfig(
        catalog=ServiceCatalog.from_file(settings.catalog_file),
        policy_cfg=PolicyConfig.from_file(settings.policy_file),
        principals=PrincipalRegistry.from_file(settings.principals_file),
        retriever=RunbookRetriever.from_directory(settings.runbooks_dir),
    )


def build_persistence(settings: Settings, *, database_url: str | None = None) -> Persistence:
    url = settings.database_url if database_url is None else database_url
    lock: RunLock = RedisRunLock(settings.redis_url) if settings.redis_url else InMemoryRunLock()
    if not url:
        return Persistence(
            InMemoryAuditLog(),
            InMemoryIdempotencyStore(),
            InMemoryApprovalStore(),
            InMemoryIncidentIndex(),
            memory_checkpointer(),
            lock,
        )
    from agentops_commander.persistence.db import apply_schema, make_pool

    pool = make_pool(url)
    apply_schema(pool)
    return Persistence(
        PostgresAuditLog(pool),
        PostgresIdempotencyStore(pool),
        PostgresApprovalStore(pool),
        PostgresIncidentIndex(pool),
        postgres_checkpointer(pool),
        lock,
        pool,
    )


def build_reasoner(settings: Settings) -> Reasoner:
    if settings.reasoner == "claude":
        from agentops_commander.reasoning.claude import ClaudeReasoner

        return ClaudeReasoner(model=settings.claude_model, effort=settings.claude_effort)
    return HeuristicReasoner()


def build_runtime(
    settings: Settings,
    *,
    static: StaticConfig,
    persistence: Persistence,
    backend: ToolBackend,
    clock: Clock,
    redactor: Redactor,
    reasoner: Reasoner | None = None,
) -> GraphRuntime:
    executor = ToolExecutor(
        backend,
        clock=clock,
        audit=persistence.audit,
        idempotency=persistence.idempotency,
        redactor=redactor,
        timeout_scale=settings.tool_timeout_scale,
    )
    deps = AgentDeps(
        catalog=static.catalog,
        policy_cfg=static.policy_cfg,
        policy=PolicyEngine(static.policy_cfg),
        tools=executor,
        reasoner=reasoner or build_reasoner(settings),
        retriever=static.retriever,
        audit=persistence.audit,
        approvals=persistence.approvals,
        incidents=persistence.incidents,
        principals=static.principals,
        clock=clock,
        redactor=redactor,
        max_structured_retries=settings.max_structured_retries,
    )
    return GraphRuntime(deps, persistence.checkpointer, persistence.lock)
