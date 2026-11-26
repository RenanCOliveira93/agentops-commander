import random

from agentops_commander.tools.redaction import Redactor
from agentops_commander.tools.retry import BACKOFF_CAP_S, RETRY_AFTER_CAP_S, backoff_delay, rule_for


def test_rule_table():
    assert rule_for("read", "rate_limited").max_attempts == 5
    assert rule_for("write", "timeout").max_attempts == 2
    for cls in ("permission_denied", "not_found", "invalid_arguments", "output_contract", "unknown"):
        assert rule_for("read", cls).max_attempts == 1
        assert rule_for("write", cls).max_attempts == 1


def test_full_jitter_bounds():
    rng = random.Random(1)
    rule = rule_for("read", "transient")
    for attempt in range(1, 10):
        d = backoff_delay(attempt, rng, None, rule)
        assert 0 <= d <= min(BACKOFF_CAP_S, 0.25 * 2 ** (attempt - 1))


def test_retry_after_honoured_and_capped():
    rule = rule_for("read", "rate_limited")
    assert backoff_delay(1, random.Random(1), 3.0, rule) == 3.0
    assert backoff_delay(1, random.Random(1), 999.0, rule) == RETRY_AFTER_CAP_S
    # a rule that does not honour Retry-After ignores it
    assert backoff_delay(1, random.Random(1), 3.0, rule_for("read", "transient")) <= 0.25


def test_redaction_known_secrets_and_patterns():
    r = Redactor(["simtok-abcdef123456"])
    text = r.text("Authorization: Bearer simtok-abcdef123456 user jane@example.com password=hunter2 sk_live_ABCDEFGH12")
    assert "simtok-abcdef123456" not in text and "jane@example.com" not in text
    assert "hunter2" not in text and "sk_live_ABCDEFGH12" not in text
    assert r.value({"a": ["token: xyz123456"], "n": 3}) == {"a": ["token=[REDACTED]"], "n": 3}
