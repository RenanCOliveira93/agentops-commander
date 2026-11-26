"""PostgreSQL connection pool shared by the checkpointer and the domain stores."""

from __future__ import annotations

from importlib import resources

from psycopg import Connection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

# Every connection from this pool returns rows as dicts (``row_factory=dict_row``).
Pool = ConnectionPool[Connection[DictRow]]


def normalize_url(url: str) -> str:
    """Accept SQLAlchemy-style URLs (``postgresql+psycopg://``) as well as plain libpq URLs."""
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def make_pool(url: str, *, min_size: int = 1, max_size: int = 8) -> Pool:
    # autocommit + dict_row + prepare_threshold=0 are what PostgresSaver expects from a pooled connection.
    # Our stores open explicit transactions with ``conn.transaction()`` where atomicity matters.
    pool: Pool = ConnectionPool(
        normalize_url(url),
        connection_class=Connection[DictRow],
        min_size=min_size,
        max_size=max_size,
        kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": 0},
        open=True,
    )
    pool.wait(timeout=30)
    return pool


def apply_schema(pool: Pool) -> None:
    """Create the domain tables (idempotent). LangGraph's tables are created by ``PostgresSaver.setup()``.

    ``prepare=False``: the pool prepares every statement (``prepare_threshold=0``), and a multi-statement script
    cannot be a prepared statement. The transaction plus an advisory lock make concurrent starts (API replicas, the
    ``migrate`` job) safe.
    """
    sql = resources.files("agentops_commander.persistence").joinpath("schema.sql").read_text(encoding="utf-8")
    with pool.connection() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('agentops_schema'))", prepare=False)
        conn.execute(sql, prepare=False)
