---
id: rb-api-5xx-after-deploy
title: API 5xx spike after a deployment
service_kinds: [api]
incident_types: [api_error_rate]
root_causes: [bad_deploy]
allowed_actions: [rollback_deployment]
escalation_team: payments-sre
---
## Symptoms

The HTTP 5xx rate of an API rises above 2% within minutes of a deployment. Logs show new exception types
(NullPointerException, KeyError, serialization errors, "unhandled exception in handler") that did not appear before
the release. Latency may rise because of retries from clients.

## Diagnosis

1. Query `http_5xx_rate` for the service over the last 30 minutes and find the onset.
2. List recent deployments; a deployment that finished within 30 minutes before the onset is the prime suspect.
3. Search error logs for the new version string or for exceptions that are new since the deployment.
4. Check the direct dependencies (database, payment provider, queue). If a dependency is degraded at the same time,
   the deployment may be a coincidence — do not roll back on timing alone.

## Remediation: rollback

Roll the service back to the previous version with `rollback_deployment(service, to_version=<previous_version>)`.
This requires approval from the service owner on call. Rollback is reversible: if the error rate does not recover,
redeploy the version that was running.

## Verification

After 2 minutes the 5xx rate must be below 2%. If it is not, the deployment was not the cause: restore the version
that was running before the rollback and escalate to the owning team with the evidence.

## Escalation

Escalate to payments-sre when dependencies are degraded, when no deployment correlates with the onset, or when the
rollback does not restore the error rate.
