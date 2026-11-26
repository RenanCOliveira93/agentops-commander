"""Checkpointer factory (docs/adr/0003).

* No database URL → ``InMemorySaver``: checkpoints live in the process (unit tests, quick demos).
* Database URL → ``PostgresSaver`` on the shared pool. ``setup()`` creates LangGraph's own tables (idempotent).
"""

from __future__ import annotations

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres import PostgresSaver

from agentops_commander.persistence.db import Pool


def memory_checkpointer() -> BaseCheckpointSaver:
    return InMemorySaver()


def postgres_checkpointer(pool: Pool, *, setup: bool = True) -> BaseCheckpointSaver:
    saver = PostgresSaver(pool)  # type: ignore[arg-type]
    if setup:
        saver.setup()
    return saver
