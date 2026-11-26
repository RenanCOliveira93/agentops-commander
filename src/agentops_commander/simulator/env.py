"""``SimulationEnv``: one scenario's world, backend, secrets, reasoner and runtime, wired together."""

from __future__ import annotations

from dataclasses import dataclass

from agentops_commander.clock import SimClock
from agentops_commander.config import Settings, get_settings
from agentops_commander.factory import Persistence, StaticConfig, build_persistence, build_runtime, load_static
from agentops_commander.graph.runtime import GraphRuntime
from agentops_commander.reasoning.base import Reasoner
from agentops_commander.reasoning.faulty import FaultyReasoner
from agentops_commander.reasoning.heuristic import GullibleReasoner, HeuristicReasoner
from agentops_commander.simulator.backend import (
    TOKEN_SECRET,
    CompositeBackend,
    RunbookBackend,
    SimulatedBackend,
    StaticSecretProvider,
)
from agentops_commander.simulator.faults import FaultPlan
from agentops_commander.simulator.scenarios import Scenario
from agentops_commander.simulator.world import SimulatedWorld
from agentops_commander.tools.redaction import Redactor

# Tool timeouts are scaled down in simulations so a timeout costs ~0.1 s of real time, not 5 s.
SIM_TIMEOUT_SCALE = 0.02


def scenario_reasoner(mode: str | None, base: Reasoner | None = None) -> Reasoner:
    if mode == "gullible":
        return GullibleReasoner()
    inner = base or HeuristicReasoner()
    if mode in ("malformed", "repeat", "explode"):
        return FaultyReasoner(inner, mode=mode)
    return inner


@dataclass
class SimulationEnv:
    scenario: Scenario
    clock: SimClock
    world: SimulatedWorld
    backend: SimulatedBackend
    static: StaticConfig
    persistence: Persistence
    runtime: GraphRuntime
    secrets: StaticSecretProvider
    settings: Settings
    reasoner: Reasoner

    @classmethod
    def build(
        cls,
        scenario: Scenario,
        *,
        settings: Settings | None = None,
        persistence: Persistence | None = None,
        static: StaticConfig | None = None,
        base_reasoner: Reasoner | None = None,
    ) -> SimulationEnv:
        settings = (settings or get_settings()).model_copy(update={"tool_timeout_scale": SIM_TIMEOUT_SCALE})
        static = static or load_static(settings)
        if scenario.agent_permissions is not None:
            catalog = static.catalog.model_copy(deep=True)
            catalog.tenants[scenario.world.tenant_id].agent_permissions = list(scenario.agent_permissions)
            static = StaticConfig(catalog, static.policy_cfg, static.principals, static.retriever)
        clock = SimClock()
        world = SimulatedWorld(scenario.world, static.catalog, static.policy_cfg.thresholds_dict(), clock)
        secrets = StaticSecretProvider({TOKEN_SECRET: world.api_token})
        backend = SimulatedBackend(world, secrets, FaultPlan([_copy_rule(r) for r in scenario.faults]))
        composite = CompositeBackend(backend, {"retrieve_runbook": RunbookBackend(static.retriever)})
        persistence = persistence or build_persistence(settings, database_url="")
        reasoner = scenario_reasoner(scenario.reasoner_mode, base_reasoner)
        runtime = build_runtime(
            settings,
            static=static,
            persistence=persistence,
            backend=composite,
            clock=clock,
            redactor=Redactor(secrets.values()),
            reasoner=reasoner,
        )
        return cls(scenario, clock, world, backend, static, persistence, runtime, secrets, settings, reasoner)

    def new_process(self) -> GraphRuntime:
        """A fresh runtime (new compiled graph, new executor) on the *same* persistence — models a restarted
        process after a crash."""
        composite = CompositeBackend(self.backend, {"retrieve_runbook": RunbookBackend(self.static.retriever)})
        self.runtime = build_runtime(
            self.settings,
            static=self.static,
            persistence=self.persistence,
            backend=composite,
            clock=self.clock,
            redactor=Redactor(self.secrets.values()),
            reasoner=self.reasoner,
        )
        return self.runtime


def _copy_rule(rule):  # type: ignore[no-untyped-def]
    from dataclasses import replace

    return replace(rule, fired=0, match=dict(rule.match))
