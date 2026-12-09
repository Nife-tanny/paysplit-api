"""Writing audit log entries.

record() only ADDS the row to the current database transaction. It is saved
by the same commit as the action itself, so an action and its audit entry are
saved together or not at all (no action without a record, no record of an
action that was rolled back).
"""

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.models.audit_log import AuditLog


@dataclass(frozen=True)
class RequestContext:
    """Facts about the incoming request that audit entries and sessions need."""

    ip_address: str | None = None
    user_agent: str | None = None
    request_id: str | None = None


SYSTEM_CONTEXT = RequestContext()


def record(
    db: Session,
    ctx: RequestContext,
    action: str,
    *,
    actor_type: str,
    actor_id: uuid.UUID | None = None,
    target_type: str | None = None,
    target_id: uuid.UUID | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Add an audit entry. `details` must hold ids and reasons only, never personal data."""
    db.add(
        AuditLog(
            actor_type=actor_type,
            actor_id=actor_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            ip_address=ctx.ip_address,
            request_id=ctx.request_id,
            details=details or {},
        )
    )
