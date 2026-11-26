"""Retry rules per error class and profile, and the back-off formula (docs/adr/0008).

``max_attempts`` counts the first attempt: 1 means "never retry".
"""

from __future__ import annotations

import random
from dataclasses import dataclass


@dataclass(frozen=True)
class RetryRule:
    max_attempts: int
    honor_retry_after: bool = False


RETRY_TABLE: dict[str, dict[str, RetryRule]] = {
    "read": {
        "rate_limited": RetryRule(5, honor_retry_after=True),
        "timeout": RetryRule(3),
        "transient": RetryRule(4),
    },
    "write": {
        # Writes are retried only because every write carries a derived idempotency key (docs/adr/0005).
        "rate_limited": RetryRule(3, honor_retry_after=True),
        "timeout": RetryRule(2),
        "transient": RetryRule(3),
    },
}
NO_RETRY = RetryRule(1)

BACKOFF_BASE_S = 0.25
BACKOFF_CAP_S = 8.0
RETRY_AFTER_CAP_S = 30.0


def rule_for(profile: str, error_class: str) -> RetryRule:
    """Classes absent from the table (permission_denied, not_found, invalid_arguments, output_contract, unknown)
    never retry."""
    return RETRY_TABLE.get(profile, {}).get(error_class, NO_RETRY)


def backoff_delay(attempt: int, rng: random.Random, retry_after_s: float | None, rule: RetryRule) -> float:
    """Delay before attempt ``attempt + 1``.

    * The target told us when to come back (``Retry-After``) and the rule honours it → wait that long (capped).
    * Otherwise "full jitter": a uniform random delay between 0 and ``min(cap, base * 2**(attempt-1))``. Jitter
      spreads retries of many clients so they do not hit the recovering service at the same instant.
    """
    if rule.honor_retry_after and retry_after_s is not None:
        return min(max(retry_after_s, 0.0), RETRY_AFTER_CAP_S)
    ceiling = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** (attempt - 1)))
    return rng.uniform(0.0, ceiling)
