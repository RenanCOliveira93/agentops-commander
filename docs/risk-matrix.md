# Risk matrix and policy

The policy is data ([`config/policy.yaml`](../config/policy.yaml)) evaluated by deterministic code
([`policy/engine.py`](../src/agentops_commander/policy/engine.py)). The reasoner's opinion about risk is never used.

## 1. Risk by action × service tier

Service tiers come from the tenant's service catalog ([`config/service_catalog.yaml`](../config/service_catalog.yaml)):
tier 1 = revenue or safety critical (checkout, payments DB), tier 2 = important (workers, camera gateway), tier 3 =
internal.

| Action | Tier 1 | Tier 2 | Tier 3 | Reversible | Approval |
|---|---|---|---|---|---|
| `query_metrics`, `search_logs`, `get_recent_deployments`, `retrieve_runbook`, `query_camera_health` | low | low | low | n/a (read) | never |
| `create_ticket`, `notify_on_call` | low | low | low | ticket can be closed | never |
| `restart_service` | **high** | medium | medium | **no** | required |
| `rollback_deployment` | **high** | **high** | medium | yes (redeploy previous version) | required |
| any other tool name | critical | critical | critical | — | **denied** |

Rules derived from the matrix:

- `low` → `allow` (executed automatically);
- `medium` / `high` → `require_approval`; approval TTL: 60 min for medium, 30 min for high;
- `critical` → `deny`.

## 2. Policy rules (evaluated in order — the first `deny` wins)

| Rule id | Check | On failure |
|---|---|---|
| `R-KNOWN-TOOL` | the tool is a remediation tool in the catalog (reads are not "actions") | deny |
| `R-TENANT-SCOPE` | the target service exists in the **incident tenant's** catalog | deny |
| `R-TARGET-SCOPE` | the target is an affected service or a direct dependency of one | deny |
| `R-GROUNDING` | the action's tool appears in `allowed_actions` of a retrieved runbook, and `runbook_ref` points to a retrieved chunk | deny |
| `R-ONE-REMEDIATION` | no other remediation was already executed in this incident (compensation excluded) | deny |
| `R-FREEZE` | the tenant is not in a change freeze (`change_freeze: true` blocks every write except ticket/page) | deny |
| `R-RBAC` | the agent's service account has the permission (optionally scoped to the target service) | deny |
| `R-ARGS` | the arguments validate against the tool's input model | deny |
| `R-RISK-MATRIX` | compute risk from §1 | — |
| `R-APPROVAL` | medium/high risk requires an approval by a principal with role `approver` in the tenant | require_approval |
| `R-COMPENSATION` | attach the compensation plan (or mark irreversible) | — |

The same RBAC check runs again inside the `ToolExecutor` at execution time (defence in depth: a mis-wired graph that
skipped the policy gate would still be blocked).

## 3. Severity (deterministic)

`compute_severity(metric, value, tier)` in [`policy/severity.py`](../src/agentops_commander/policy/severity.py):

| Metric | warn | critical |
|---|---|---|
| `http_5xx_rate` (%) | 2 | 10 |
| `latency_p99_ms` | 800 | 2000 |
| `queue_depth` (messages) | 5 000 | 20 000 |
| `upstream_error_rate` (%) | 5 | 25 |
| `db_connections_used_pct` | 80 | 95 |
| `cameras_offline` (count) | 1 | 3 |

| | Tier 1 | Tier 2 | Tier 3 |
|---|---|---|---|
| ≥ critical | sev1 | sev2 | sev3 |
| ≥ warn | sev2 | sev3 | sev4 |
| below warn | sev3 | sev4 | sev4 |

## 4. Recovery thresholds (verify)

A service is considered recovered when the triggering metric is **below its warn threshold** for the verification
window, and (for cameras) the camera reports `online`. Settle time before measuring: 120 s of (virtual) time.

## 5. Who may approve

`config/principals.yaml` maps API keys (stored as SHA-256 hashes) to principals with `tenant` and `roles`.
`approver` may decide approvals for its own tenant only. The agent's own service account cannot approve. An approval
is bound to the action hash and expires (TTL above). A decision for a different hash, after expiry, or from the
wrong tenant/role is rejected and audited.
