import pytest

from agentops_commander.policy.severity import compute_severity, max_severity, threshold_level


@pytest.mark.parametrize(
    ("metric", "value", "tier", "expected"),
    [
        ("http_5xx_rate", 12.0, 1, "sev1"),
        ("http_5xx_rate", 3.0, 1, "sev2"),
        ("http_5xx_rate", 0.5, 1, "sev3"),
        ("queue_depth", 25000, 2, "sev2"),
        ("queue_depth", 6000, 2, "sev3"),
        ("cameras_offline", 1, 2, "sev3"),
        (None, None, 1, "sev2"),  # unknown metric on tier 1: cautious
        (None, None, 2, "sev4"),
    ],
)
def test_severity_matrix(static, metric, value, tier, expected):
    assert compute_severity(static.policy_cfg, metric, value, tier) == expected


def test_threshold_boundaries_inclusive(static):
    assert threshold_level(static.policy_cfg, "http_5xx_rate", 10.0) == "critical"
    assert threshold_level(static.policy_cfg, "http_5xx_rate", 2.0) == "warn"
    assert threshold_level(static.policy_cfg, "unknown_metric", 1.0) == "unknown"


def test_max_severity():
    assert max_severity("sev3", "sev1") == "sev1"
    assert max_severity(None, "sev2") == "sev2"
    assert max_severity(None, None) == "sev4"
