---
id: rb-external-dependency-outage
title: External provider outage
service_kinds: [external, api]
incident_types: [external_dependency, api_error_rate]
root_causes: [external_outage]
allowed_actions: []
escalation_team: vendor-management
---
## Symptoms

Upstream error rate from an external provider above 5%; callers log "upstream 503", "provider unavailable",
"connection reset by peer" or "circuit breaker open" for the provider host.

## Diagnosis

1. Query `upstream_error_rate` for the provider.
2. Confirm callers have no recent deployment that would explain the errors.
3. Check the provider status page reference in the logs ("status: major_outage").

## Escalation

Nothing in our systems can fix a provider outage. Open a ticket, page vendor management to contact the provider,
and notify the owning team of the callers so they can enable degraded mode. Do not roll back or restart callers.
