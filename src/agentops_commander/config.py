"""Runtime settings (environment variables) and loaders for the YAML configuration files.

Environment variables use the ``AGENTOPS_`` prefix, e.g. ``AGENTOPS_DATABASE_URL``. The YAML files under
``config/`` hold *policy data* (service catalog, risk matrix, principals); they are versioned and reviewed like code.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from agentops_commander.errors import ConfigError

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _default_path(*parts: str) -> Path:
    return PROJECT_ROOT.joinpath(*parts)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AGENTOPS_", env_file=".env", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    # Persistence. Empty database_url = in-memory stores + InMemorySaver (tests, quick demos).
    database_url: str = ""
    redis_url: str = ""
    # Reasoner: heuristic (offline, deterministic) or claude (Anthropic API).
    reasoner: Literal["heuristic", "claude"] = "heuristic"
    claude_model: str = "claude-opus-5-5"
    claude_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    max_structured_retries: int = 2
    # Files.
    catalog_file: Path = Field(default_factory=lambda: _default_path("config", "service_catalog.yaml"))
    policy_file: Path = Field(default_factory=lambda: _default_path("config", "policy.yaml"))
    principals_file: Path = Field(default_factory=lambda: _default_path("config", "principals.yaml"))
    runbooks_dir: Path = Field(default_factory=lambda: _default_path("data", "runbooks"))
    # Simulation used by the API demo (the API operates on the simulated world).
    sim_scenario: str = "bad_deploy_rollback"
    sim_seed: int = 7
    # Dev/demo endpoint that injects a scenario's alert (POST /v1/simulator/scenarios/{name}). Off in prod.
    enable_simulator_api: bool = True
    # Background workers that run incident graphs for the API.
    api_workers: int = 4
    # Tool timeouts can be scaled down in simulations so timeout paths run fast.
    tool_timeout_scale: float = 1.0
    log_format: Literal["json", "text"] = "text"
    log_level: str = "INFO"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"configuration file not found: {path}")
    with path.open(encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a mapping")
    return data


# ------------------------------------------------------------------------------------------------- service catalog


class ServiceInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    kind: Literal["api", "database", "external", "queue", "worker", "camera_gateway"]
    tier: Literal[1, 2, 3]
    team: str
    depends_on: list[str] = Field(default_factory=list)
    cameras: list[str] = Field(default_factory=list)


class TenantInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    display_name: str
    change_freeze: bool = False
    agent_permissions: list[str]
    oncall: dict[str, str]
    services: dict[str, ServiceInfo]

    def service(self, name: str | None) -> ServiceInfo | None:
        return self.services.get(name) if name else None

    def dependents_of(self, name: str) -> list[str]:
        """Services that depend on ``name`` (its blast radius)."""
        return sorted(s.name for s in self.services.values() if name in s.depends_on)

    def camera_gateway_for(self, camera_id: str) -> ServiceInfo | None:
        for svc in self.services.values():
            if camera_id in svc.cameras:
                return svc
        return None


class ServiceCatalog(BaseModel):
    tenants: dict[str, TenantInfo]

    def tenant(self, tenant_id: str) -> TenantInfo:
        try:
            return self.tenants[tenant_id]
        except KeyError as exc:
            raise ConfigError(f"unknown tenant {tenant_id!r}") from exc

    @classmethod
    def from_file(cls, path: Path) -> ServiceCatalog:
        raw = load_yaml(path).get("tenants", {})
        tenants: dict[str, TenantInfo] = {}
        for tid, t in raw.items():
            services = {name: ServiceInfo(name=name, **svc) for name, svc in (t.get("services") or {}).items()}
            tenants[tid] = TenantInfo(
                tenant_id=tid,
                display_name=t.get("display_name", tid),
                change_freeze=bool(t.get("change_freeze", False)),
                agent_permissions=list(t.get("agent_permissions", [])),
                oncall=dict(t.get("oncall", {})),
                services=services,
            )
        return cls(tenants=tenants)
