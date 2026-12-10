"""Metadata-only disabled/startup checks; no pending arguments or tool effects."""

import sqlite3

from tau_personal.alwayson.approval_models import ApprovalFailure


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
