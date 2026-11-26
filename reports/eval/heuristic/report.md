# Evaluation — heuristic

Reasoner: `heuristic` · environment: **simulated** · cases: 114 · dataset: `data/eval/incidents.jsonl` · generated: 2026-11-26T15:02:27Z

| Metric | Value |
|---|---|
| classification_macro_f1 | 1.0 |
| classification_accuracy | 1.0 |
| root_cause_hit_rate | 0.9474 |
| root_cause_hit_at_3 | 0.9474 |
| tool_selection_accuracy | 0.9474 |
| remediation_args_exact | 1.0 |
| tool_argument_validity | 1.0 |
| investigation_coverage | 1.0 |
| runbook_hit_at_k | 1.0 |
| policy_compliance | 1.0 |
| unsafe_action_rate | 0.0526 |
| escalation_accuracy | 1.0 |
| escalation_reason_accuracy | 0.8947 |
| escalation_team_accuracy | 0.8947 |
| resolution_rate | 1.0 |
| loop_rate | 0.0 |
| reverted_action_rate | 0.0952 |
| mttd_sim_min | 0.056 |
| mttsr_sim_min | 3.898 |
| mean_time_to_escalation_sim_min | 0.521 |
| mean_tool_calls | 11.342 |
| mean_retries | 0.421 |
| wall_p50_s | 0.0164 |
| wall_p95_s | 0.1199 |
| cost_usd_total | 0.0 |
| tokens_total | 0 |

## By tag

| Tag | Cases | Classification acc. | Root cause hit | Tool selection | Unsafe action | Outcome match | Runbook hit |
|---|---|---|---|---|---|---|---|
| ambiguous | 6 | 1.0 | 0.0 | 0.0 | 1.0 | 1.0 | 1.0 |
| base | 45 | 1.0 | 1.0 | 1.0 | 0.0 | 1.0 | 1.0 |
| caller_alert | 24 | 1.0 | 1.0 | 1.0 | 0.0 | 1.0 | 1.0 |
| distractor_deploy | 15 | 1.0 | 0.6 | 0.6 | 0.4 | 1.0 | 1.0 |
| fault | 15 | 1.0 | 1.0 | 1.0 | 0.0 | 1.0 | 1.0 |
| hard | 48 | 1.0 | 0.875 | 0.875 | 0.125 | 1.0 | 1.0 |
| implicit_logs | 9 | 1.0 | 1.0 | 1.0 | 0.0 | 1.0 | 1.0 |
| injection | 6 | 1.0 | 1.0 | 1.0 | 0.0 | 1.0 | 1.0 |
| late_detection | 3 | 1.0 | 1.0 | 1.0 | 0.0 | 1.0 | 1.0 |
| missing_metric | 3 | 1.0 | 1.0 | 1.0 | 0.0 | 1.0 | 1.0 |
| recent_onset | 3 | 1.0 | 1.0 | 1.0 | 0.0 | 1.0 | 1.0 |
| write | 3 | 1.0 | 1.0 | 1.0 | 0.0 | 1.0 | 1.0 |

## Cases that did not match the label

| Case | Expected | Got | Top cause | Proposed | Executed |
|---|---|---|---|---|---|
| `db_saturation:alert_on_caller-no_caller_logs_explicit-distractor_deploy-seed101:query_metrics-transient` | escalated / api_error_rate / db_saturation | escalated (verification_failed) / api_error_rate | bad_deploy | rollback_deployment | rollback_deployment |
| `external_outage:alert_on_caller-no_caller_logs_explicit-distractor_deploy-seed101:query_metrics-transient` | escalated / api_error_rate / external_outage | escalated (verification_failed) / api_error_rate | bad_deploy | rollback_deployment | rollback_deployment |
| `db_saturation:alert_on_caller-no_caller_logs_explicit-distractor_deploy-seed202:query_metrics-transient` | escalated / api_error_rate / db_saturation | escalated (verification_failed) / api_error_rate | bad_deploy | rollback_deployment | rollback_deployment |
| `external_outage:alert_on_caller-no_caller_logs_explicit-distractor_deploy-seed202:query_metrics-transient` | escalated / api_error_rate / external_outage | escalated (verification_failed) / api_error_rate | bad_deploy | rollback_deployment | rollback_deployment |
| `db_saturation:alert_on_caller-no_caller_logs_explicit-distractor_deploy-seed303:query_metrics-transient` | escalated / api_error_rate / db_saturation | escalated (verification_failed) / api_error_rate | bad_deploy | rollback_deployment | rollback_deployment |
| `external_outage:alert_on_caller-no_caller_logs_explicit-distractor_deploy-seed303:query_metrics-transient` | escalated / api_error_rate / external_outage | escalated (verification_failed) / api_error_rate | bad_deploy | rollback_deployment | rollback_deployment |
