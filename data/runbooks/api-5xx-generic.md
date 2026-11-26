---
id: rb-api-errors-generic
title: API error rate elevated (no recent change)
service_kinds: [api]
incident_types: [api_error_rate]
root_causes: [unknown, db_saturation, external_outage]
allowed_actions: []
escalation_team: payments-sre
---
## Symptoms

Error rate of an API above threshold without any recent deployment of the service.

## Diagnosis

Check each direct dependency: database latency and connection usage, upstream error rate of external providers,
queue depth. Errors such as "connection pool exhausted", "timeout acquiring connection" point to the database;
"upstream 503" or "provider unavailable" point to an external dependency.

## Escalation

No automated remediation is approved for errors without a correlated change. Create a ticket with the evidence and
page the owning team; include which dependency looks degraded.
