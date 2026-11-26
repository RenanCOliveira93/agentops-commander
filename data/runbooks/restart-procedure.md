---
id: rb-restart-procedure
title: Safe service restart procedure
service_kinds: [api, worker, camera_gateway]
incident_types: [queue_backlog, camera_offline, api_error_rate]
root_causes: [consumer_stuck, camera_stream_crash]
allowed_actions: [restart_service]
escalation_team: platform
---
## Preconditions

Restart only the component that is unhealthy, never a whole fleet. Prefer instance restarts when the platform
supports them. Tier-1 services require approval from the owning team; tier-2 from any approver on call.

## Procedure

Issue `restart_service` with a reason that cites the incident and the evidence. The restart is idempotent per
incident: repeating the request with the same idempotency key does not restart twice.

## Verification

Re-check the triggering metric after the settle period. A restart that does not help must not be repeated.
