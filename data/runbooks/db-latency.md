---
id: rb-db-latency
title: Database latency and connection saturation
service_kinds: [database, api]
incident_types: [db_latency, api_error_rate]
root_causes: [db_saturation]
allowed_actions: []
escalation_team: dba
---
## Symptoms

p99 query latency above 800 ms, connection usage above 80%, callers log "timeout acquiring connection",
"connection pool exhausted", "lock wait timeout exceeded" or "slow query".

## Diagnosis

1. Query `latency_p99_ms` and `db_connections_used_pct` for the database.
2. Search the database logs for "lock wait", "slow query", "too many connections".
3. Check whether a caller was recently deployed (a new query pattern can saturate the pool).

## Escalation

Database saturation is handled by the DBA on call: killing sessions, failing over or changing pool sizes are not
automated. Create a ticket with the evidence and page the DBA. Do not restart callers or the database.
