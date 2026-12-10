"""V3 additive schema; existing pending columns and legacy rows remain untouched."""

from tau_personal.alwayson.schema import INDEXES, TRIGGERS, V2_TABLES

RUN_ADDITIONS = {
    "parked_at": "TEXT NOT NULL DEFAULT ''",
    "version": "INTEGER NOT NULL DEFAULT 1 CHECK(version>=1)",
    "phase": "TEXT NOT NULL DEFAULT 'agent'",
}
RUNS_V3 = V2_TABLES["runs"].replace(
    "      FOREIGN KEY(origin_instance",
    ",".join(f"{name} {ddl}" for name, ddl in RUN_ADDITIONS.items())
    + ", FOREIGN KEY(origin_instance",
)
APPROVAL_TABLES = {
    "approvals": """CREATE TABLE approvals(
      scope_id TEXT NOT NULL REFERENCES service_scope(id),tool_name TEXT NOT NULL,
      mode TEXT NOT NULL CHECK(mode IN ('allow','ask','deny')),
      revision INTEGER NOT NULL CHECK(revision>=1),
      created_at TEXT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(scope_id,tool_name))""",
    "approval_requests": """CREATE TABLE approval_requests(
      run_id INTEGER PRIMARY KEY REFERENCES runs(id),
      scope_id TEXT NOT NULL REFERENCES service_scope(id),
      conversation_id TEXT NOT NULL REFERENCES conversations(id),code TEXT NOT NULL UNIQUE
      CHECK(length(code)=10 AND code NOT GLOB '*[^0123456789ABCDEFGHJKMNPQRSTVWXYZ]*'),
      tool_name TEXT NOT NULL,safe_label TEXT NOT NULL,safe_summary TEXT NOT NULL,
      requested_at TEXT NOT NULL,remind_at TEXT NOT NULL,expires_at TEXT NOT NULL,
      ready_at TEXT,settled_native_anchor TEXT,settled_branch_hash TEXT,reminded_at TEXT,
      decided_at TEXT,decision TEXT CHECK(decision IN ('approve','deny','cancel')),
      decided_by_ref TEXT,decision_source_ref TEXT)""",
    "approval_executions": """CREATE TABLE approval_executions(
      run_id INTEGER PRIMARY KEY REFERENCES approval_requests(run_id),pending_hash TEXT NOT NULL,
      attempt_id TEXT NOT NULL UNIQUE,executor_revision TEXT NOT NULL,started_at TEXT NOT NULL,
      ended_at TEXT,outcome_code TEXT,safe_result TEXT,result_hash TEXT,
      outcome_event_id INTEGER UNIQUE REFERENCES events(id))""",
    "approval_slots": """CREATE TABLE approval_slots(
      scope_id TEXT NOT NULL REFERENCES service_scope(id),
      conversation_id TEXT NOT NULL REFERENCES conversations(id),
      run_id INTEGER NOT NULL UNIQUE REFERENCES approval_requests(run_id),
      PRIMARY KEY(scope_id,conversation_id))""",
}
V3_TABLES = {**V2_TABLES, "runs": RUNS_V3, **APPROVAL_TABLES}
V3_INDEXES = {
    **INDEXES,
    "approval_deadlines": "CREATE INDEX approval_deadlines "
    "ON approval_requests(scope_id,expires_at,run_id)",
}
V3_TRIGGERS = {
    **TRIGGERS,
    "approval_frozen": """CREATE TRIGGER approval_frozen BEFORE UPDATE OF
      pending_call,pending_hash,origin_instance,conversation_id,route_id,native_session_id,
      session_mode,source,parked_at ON runs
      WHEN EXISTS(SELECT 1 FROM approval_requests WHERE run_id=OLD.id) AND (
      NEW.pending_call IS NOT OLD.pending_call OR NEW.pending_hash IS NOT OLD.pending_hash
      OR NEW.origin_instance IS NOT OLD.origin_instance
      OR NEW.conversation_id IS NOT OLD.conversation_id
      OR NEW.route_id IS NOT OLD.route_id OR NEW.native_session_id IS NOT OLD.native_session_id
      OR NEW.session_mode IS NOT OLD.session_mode OR NEW.source IS NOT OLD.source
      OR NEW.parked_at IS NOT OLD.parked_at)
      BEGIN SELECT RAISE(ABORT,'Immutable approval context'); END""",
}
