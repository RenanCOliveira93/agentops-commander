---
id: rb-escalation-policy
title: On-call escalation policy
service_kinds: [api, database, external, queue, worker, camera_gateway]
incident_types: [api_error_rate, camera_offline, queue_backlog, db_latency, external_dependency, unknown]
root_causes: [unknown, db_saturation, external_outage]
allowed_actions: []
escalation_team: platform
---
## When to escalate

Escalate when the cause is unknown, when the runbook names a human team, when an action is denied or rejected, when
verification fails, or when the investigation stops making progress.

## What to include

The incident id, severity, affected services, top hypothesis with confidence, the evidence ids that support it, what
was attempted and its result, and the approval decision if any.

## Severity and paging

sev1 and sev2 page the owning team immediately; sev3 and sev4 create a ticket and page during business hours.
