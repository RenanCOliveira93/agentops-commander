"""Durable state that is *not* the LangGraph checkpoint: audit trail, idempotency, approvals, incident index, locks.

Each store has a Protocol, an in-memory implementation (unit tests, quick demos) and a PostgreSQL implementation.
"""
