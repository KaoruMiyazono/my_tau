"""Metadata-only disabled/startup checks; no pending arguments or tool effects."""

import sqlite3

from tau_personal.alwayson.approval_models import ApprovalFailure
from tau_personal.alwayson.validation import utc_stamp


def observe_clock(db: sqlite3.Connection, now: str) -> str:
    """Observe within the caller's transaction; never extend an observed deadline."""
    try:
        utc_stamp(now)
    except ValueError:
        raise ApprovalFailure("clock") from None
    row = db.execute("SELECT value FROM meta WHERE key='approval_clock'").fetchone()
    if row:
        try:
            utc_stamp(str(row[0]))
        except ValueError:
            raise ApprovalFailure("clock") from None
    effective = max(now, str(row[0])) if row else now
    db.execute("INSERT OR REPLACE INTO meta VALUES('approval_clock',?)", (effective,))
    return effective


def require_runtime_safe(db: sqlite3.Connection, approval_access: str) -> None:
    if approval_access != "disabled":
        raise ApprovalFailure("not_ready")  # inspection handles must never drive partial execution
    require_disabled_safe(db)


def require_disabled_safe(db: sqlite3.Connection) -> None:
    if (
        db.execute("SELECT 1 FROM approval_slots LIMIT 1").fetchone()
        or db.execute(
            "SELECT 1 FROM approval_requests a JOIN runs r ON r.id=a.run_id "
            "WHERE r.phase!='approval_recorded' LIMIT 1"
        ).fetchone()
        or db.execute(
            "SELECT 1 FROM approval_executions WHERE ended_at IS NULL "
            "OR outcome_event_id IS NULL LIMIT 1"
        ).fetchone()
        or db.execute(
            "SELECT 1 FROM runs WHERE status IN "
            "('parked','approved_queued','executing_approved','execution_unknown') LIMIT 1"
        ).fetchone()
    ):
        raise ApprovalFailure("unresolved")
