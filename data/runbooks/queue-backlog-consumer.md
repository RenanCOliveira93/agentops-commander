---
id: rb-queue-backlog-consumer
title: Queue backlog with a stuck consumer
service_kinds: [queue, worker]
incident_types: [queue_backlog]
root_causes: [consumer_stuck]
allowed_actions: [restart_service]
escalation_team: platform
---
## Symptoms

Queue depth grows steadily (above 5 000 messages) while the producer rate is normal. Consumer lag increases. The
worker logs "heartbeat missed", "consumer group rebalance stuck" or stop logging "processed batch" lines.

## Diagnosis

1. Query `queue_depth` for the queue and `consumer_lag_s` for the worker.
2. Search the worker logs for "heartbeat", "rebalance", "stuck", "processed batch".
3. Check the worker's downstream dependency (inventory-api). If the dependency is failing, restarting the worker
   will not help.

## Remediation: restart consumer

Restart the worker with `restart_service(service=<worker>)`. Requires approval (the restart drops in-flight
messages, which are redelivered). A restart is irreversible; if the backlog does not start draining, escalate.

## Verification

Within 2 minutes queue depth must fall below 5 000 or be clearly decreasing and consumer lag below 120 s.

## Escalation

Escalate to platform when a downstream dependency is failing or the restart does not drain the queue.
