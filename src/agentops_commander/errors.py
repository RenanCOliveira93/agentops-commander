"""Typed errors.

Tool backends raise :class:`ToolError` subclasses; the executor classifies every failure by ``error_class`` and looks
up the retry rule for that class (tools/retry.py). Anything that is not a ToolError is classified as ``unknown``.
"""

from __future__ import annotations


class AgentOpsError(Exception):
    """Base class for errors raised by this package."""


class ToolError(AgentOpsError):
    error_class = "unknown"

    def __init__(self, message: str = "", *, retry_after_s: float | None = None) -> None:
        super().__init__(message or self.error_class)
        self.retry_after_s = retry_after_s


class RateLimited(ToolError):
    """HTTP 429. ``retry_after_s`` carries the Retry-After header when the target sent one."""

    error_class = "rate_limited"


class ToolTimeout(ToolError):
    error_class = "timeout"


class TransientError(ToolError):
    """HTTP 502/503/504 or a connection reset — worth retrying."""

    error_class = "transient"


class PermissionDenied(ToolError):
    """HTTP 401/403 from the target system. Never retried."""

    error_class = "permission_denied"


class NotFound(ToolError):
    error_class = "not_found"


class OutputContractError(ToolError):
    """The target returned data that does not match the tool's output model."""

    error_class = "output_contract"


class StructuredOutputError(AgentOpsError):
    """The reasoner's output stayed invalid after the allowed re-generations."""

    def __init__(self, message: str, *, attempts: int, last_output: str) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.last_output = last_output[:2000]


class ConfigError(AgentOpsError):
    pass


class SimulatedCrash(BaseException):
    """Raised by the simulator to model the process dying mid-node.

    It derives from BaseException (like KeyboardInterrupt) so that ``node_guard`` does not convert it into a handled
    error: the run really stops, and the test must resume it from the last checkpoint.
    """
