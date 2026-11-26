"""Authentication and role checks for the API.

Two ways to present an API key, both checked against ``config/principals.yaml`` (SHA-256 hashes only):

* ``X-API-Key: <key>`` — for machines (alert sources, scripts);
* HTTP Basic with the key as the *password* (any username) — lets a browser open the approval page natively.

The principal's tenant scopes every lookup. Roles are checked here, and approvals are checked again inside the
graph (``await_approval``) — the API is not the only line of defence.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable

from fastapi import Depends, HTTPException, Request, status

from agentops_commander.security import Principal

BASIC_CHALLENGE = {"WWW-Authenticate": 'Basic realm="agentops", charset="UTF-8"'}


def _presented_key(request: Request) -> str | None:
    if key := request.headers.get("x-api-key"):
        return key
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth[6:], validate=True).decode()
        except (binascii.Error, UnicodeDecodeError):
            return None
        return decoded.partition(":")[2] or None
    return None


def current_principal(request: Request) -> Principal:
    principal = request.app.state.service.static.principals.authenticate(_presented_key(request))
    if principal is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing or invalid API key", headers=BASIC_CHALLENGE)
    return principal


def require(role: str) -> Callable[..., Principal]:
    """Dependency factory: the authenticated principal, which must hold ``role``."""

    def dependency(principal: Principal = Depends(current_principal)) -> Principal:
        if not principal.has(role):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"role {role!r} required")
        return principal

    return dependency
