"""Atomic known-schema upgrades; no Native history, model, transport or retry."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path
from uuid import uuid4

from tau_personal.alwayson.approval_schema import (
    APPROVAL_TABLES,
    RUN_ADDITIONS,
    V3_INDEXES,
    V3_TABLES,
    V3_TRIGGERS,
)
from tau_personal.alwayson.models import BindingMismatch, LegacyBinding, ServiceScope
from tau_personal.alwayson.schema import (
    DEFAULT_CONVERSATION,
    DEFAULT_INSTANCE,
    DEFAULT_ROUTE,
    INDEXES,
    LEGACY_COLUMNS,
    TRIGGERS,
    V1_TABLES,
    V2_TABLES,
)


class SchemaFailure(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Unsupported or inconsistent platform schema")


def _normal(sql: str) -> tuple[str, ...]:
    # Whitespace/case normalization must NOT change quoted SQL values.
    tokens = re.findall(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|[A-Za-z_][A-Za-z_0-9]*|[^\s]", sql)
    values = [
        token if token.startswith(("'", '"')) else token.lower() for token in tokens if token != ";"
    ]
    if values[:5] == ["create", "table", "if", "not", "exists"]:
        del values[2:5]
    if values[:5] == ["create", "index", "if", "not", "exists"]:
        del values[2:5]
    return tuple(values)


def _objects(db: sqlite3.Connection, kind: str) -> dict[str, str]:
    return {
        str(name): str(sql)
        for name, sql in db.execute(
            "SELECT name,sql FROM sqlite_master WHERE type=? AND sql IS NOT NULL "
            "AND name NOT LIKE 'sqlite_%'",
            (kind,),
        )
    }


def _checkpoint(db: sqlite3.Connection, stage: str) -> None:
    """No-op deterministic fault seam for disposable migration tests."""


def _known(db: sqlite3.Connection, version: str | None) -> bool:
    tables = _objects(db, "table")
    if not tables:
        if version is not None:
            raise SchemaFailure()
        return False
    expected = V3_TABLES if version == "3" else V2_TABLES if version == "2" else V1_TABLES
    names = set(tables)
    if version not in {None, "1", "2", "3"} or (
        names != set(expected)
        and not (
            version in {None, "1"} and names == {"meta", "requests", "session_numbers", "outbox"}
        )
    ):
        raise SchemaFailure()
    if any(_normal(sql) != _normal(expected[name]) for name, sql in tables.items()):
        raise SchemaFailure()
    if _objects(db, "view"):
        raise SchemaFailure()
    indexes = _objects(db, "index")
    wanted = (
        V3_INDEXES
        if version == "3"
        else INDEXES
        if version == "2"
        else {name: INDEXES[name] for name in ("events_status", "timers_due", "runs_status")}
        if "events" in names
        else {}
    )
    if indexes != wanted and {k: _normal(v) for k, v in indexes.items()} != {
        k: _normal(v) for k, v in wanted.items()
    }:
        raise SchemaFailure()
    triggers = _objects(db, "trigger")
    if version in {"2", "3"}:
        # Additive upgrade preserves operator triggers; required core definitions must match.
        required = V3_TRIGGERS if version == "3" else TRIGGERS
        if any(_normal(triggers.get(name, "")) != _normal(sql) for name, sql in required.items()):
            raise SchemaFailure()
    elif triggers:
        # Do not silently discard unknown old triggers during table replacement.
        raise SchemaFailure()
    return True


def _scope(
    db: sqlite3.Connection,
    encoded: str,
    binding: LegacyBinding,
    requested: ServiceScope | None,
    adopt: bool,
) -> None:
    workspace = str(Path(binding[3]).resolve())
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    if requested is not None and str(requested.workspace) != workspace:
        raise BindingMismatch()
    row = db.execute(
        "SELECT id,owner,workspace,legacy_hash,explicit,version FROM service_scope"
    ).fetchone()
    if row is None:
        db.execute(
            "INSERT INTO service_scope(id,owner,workspace,legacy_hash,explicit) VALUES(?,?,?,?,?)",
            (
                uuid4().hex,
                requested.owner if requested else None,
                workspace,
                digest,
                int(requested is not None),
            ),
        )
        return
    if row[2] != workspace or row[3] != digest:
        raise BindingMismatch()
    if requested is None:
        return  # Compatibility caller is confined to the default Telegram route.
    if row[4]:
        if row[1] != requested.owner:
            raise BindingMismatch()
    elif adopt:
        db.execute(
            "UPDATE service_scope SET owner=?,explicit=1,version=version+1", (requested.owner,)
        )
    else:
        raise BindingMismatch()


def _bootstrap(
    db: sqlite3.Connection, encoded: str, binding: LegacyBinding, scope: ServiceScope | None
) -> None:
    _scope(db, encoded, binding, scope, False)
    scope_id = db.execute("SELECT id FROM service_scope").fetchone()[0]
    db.execute(
        "INSERT INTO channel_bindings(id,scope_id,kind,binding_hash) VALUES(?,?,'telegram',?)",
        (DEFAULT_INSTANCE, scope_id, hashlib.sha256(encoded.encode()).hexdigest()),
    )
    db.execute(
        "INSERT INTO conversations VALUES(?,?,?)",
        (DEFAULT_CONVERSATION, DEFAULT_INSTANCE, str(binding[2])),
    )
    db.execute(
        "INSERT INTO reply_routes(id,instance_id,conversation_id,target_ref) VALUES(?,?,?,?)",
        (DEFAULT_ROUTE, DEFAULT_INSTANCE, DEFAULT_CONVERSATION, str(binding[2])),
    )
    meta = dict(db.execute("SELECT key,value FROM meta"))
    offset = str(meta.get("offset", "0"))
    if not offset.isascii() or not offset.isdecimal() or int(offset) < 0:
        raise SchemaFailure()
    db.execute(
        "INSERT INTO source_cursors(instance_id,value) VALUES(?,?)", (DEFAULT_INSTANCE, offset)
    )
    db.execute(
        "INSERT INTO native_sessions SELECT native_id,? FROM session_numbers",
        (DEFAULT_CONVERSATION,),
    )
    for mode, key in (("main", "current_session"), ("isolated", "patrol_session")):
        if meta.get(key):
            db.execute(
                "INSERT OR IGNORE INTO native_sessions VALUES(?,?)",
                (meta[key], DEFAULT_CONVERSATION),
            )
        db.execute(
            "INSERT INTO native_routes(conversation_id,mode,native_id) VALUES(?,?,?)",
            (DEFAULT_CONVERSATION, mode, meta.get(key)),
        )


def _receipts(db: sqlite3.Connection) -> None:
    db.execute(
        """INSERT INTO ingress_receipts(instance_id,external_id,digest,digest_version,
        operation,status,legacy_message_id)
        SELECT ?,CAST(id AS TEXT),digest,1,kind,status,id FROM requests""",
        (DEFAULT_INSTANCE,),
    )
    for ident, external, kind, payload, status in db.execute(
        "SELECT id,external_id,kind,payload,status FROM events WHERE source='telegram'"
    ).fetchall():
        match = re.fullmatch(r"telegram:([1-9][0-9]*)", str(external))
        if match is None:
            continue  # Custom SDK event IDs were never Telegram message IDs.
        key = match[1]
        previous = db.execute(
            "SELECT event_id FROM ingress_receipts WHERE instance_id=? AND external_id=?",
            (DEFAULT_INSTANCE, key),
        ).fetchone()
        if previous is not None:
            if previous[0] is not None:
                raise SchemaFailure()
            db.execute(
                "UPDATE ingress_receipts SET event_id=? WHERE instance_id=? AND external_id=?",
                (ident, DEFAULT_INSTANCE, key),
            )
            continue
        # Terminal payload may have been cleared. Never read Native history to reconstruct it.
        digest = None
        if status in {"pending", "claimed"}:
            try:
                value = json.loads(payload)
            except (ValueError, TypeError):
                raise SchemaFailure() from None
            if not isinstance(value, dict):
                raise SchemaFailure()
            if isinstance(value.get("text"), str):
                digest = hashlib.sha256((str(kind) + "\0" + value["text"]).encode()).hexdigest()
        db.execute(
            "INSERT INTO ingress_receipts VALUES(?,?,?,?,?,?,NULL,?)",
            (DEFAULT_INSTANCE, key, digest, int(digest is not None), kind, status, ident),
        )


def _verify(db: sqlite3.Connection) -> None:
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise SchemaFailure()
    if db.execute("""SELECT 1 FROM native_routes r LEFT JOIN native_sessions n
        ON r.native_id=n.native_id WHERE r.native_id IS NOT NULL
        AND (n.native_id IS NULL OR n.conversation_id!=r.conversation_id) LIMIT 1""").fetchone():
        raise SchemaFailure()
    if db.execute("SELECT COUNT(*) FROM service_scope").fetchone()[0] != 1:
        raise SchemaFailure()
    meta = dict(db.execute("SELECT key,value FROM meta"))
    binding = json.loads(meta["binding"])
    channel = db.execute(
        "SELECT kind,binding_hash FROM channel_bindings WHERE id=?", (DEFAULT_INSTANCE,)
    ).fetchone()
    if channel != ("telegram", hashlib.sha256(meta["binding"].encode()).hexdigest()):
        raise SchemaFailure()
    target = db.execute(
        "SELECT instance_id,conversation_id,target_ref FROM reply_routes WHERE id=?",
        (DEFAULT_ROUTE,),
    ).fetchone()
    if target != (DEFAULT_INSTANCE, DEFAULT_CONVERSATION, str(binding[3])):
        raise SchemaFailure()
    conversation = db.execute(
        "SELECT instance_id,peer_ref FROM conversations WHERE id=?", (DEFAULT_CONVERSATION,)
    ).fetchone()
    if conversation != (DEFAULT_INSTANCE, str(binding[3])):
        raise SchemaFailure()
    identity = db.execute("SELECT owner,explicit,version FROM service_scope").fetchone()
    if (
        identity is None
        or identity[2] < 1
        or (identity[1] == 0 and identity[0] is not None)
        or (identity[1] == 1 and (not isinstance(identity[0], str) or not identity[0].strip()))
    ):
        raise SchemaFailure()
    cursor = db.execute(
        "SELECT value FROM source_cursors WHERE instance_id=?", (DEFAULT_INSTANCE,)
    ).fetchone()
    if cursor != (meta.get("offset", "0"),):
        raise SchemaFailure()
    for mode, key in (("main", "current_session"), ("isolated", "patrol_session")):
        native = db.execute(
            "SELECT native_id FROM native_routes WHERE conversation_id=? AND mode=?",
            (DEFAULT_CONVERSATION, mode),
        ).fetchone()
        if native != (meta.get(key),):
            raise SchemaFailure()
    if (
        db.execute(
            "SELECT value FROM source_cursors WHERE instance_id=?", (DEFAULT_INSTANCE,)
        ).fetchone()
        is None
    ):
        raise SchemaFailure()
    if db.execute(
        """SELECT 1 FROM requests r LEFT JOIN ingress_receipts i
       ON i.legacy_message_id=r.id AND i.instance_id=?
       WHERE i.legacy_message_id IS NULL OR i.digest IS NOT r.digest
       OR i.operation!=r.kind OR i.status!=r.status OR i.digest_version!=1
       OR i.external_id!=CAST(r.id AS TEXT) LIMIT 1""",
        (DEFAULT_INSTANCE,),
    ).fetchone():
        raise SchemaFailure()


def _upgrade_v3(db: sqlite3.Connection) -> None:
    for name, ddl in RUN_ADDITIONS.items():
        db.execute(f"ALTER TABLE runs ADD COLUMN {name} {ddl}")
    _checkpoint(db, "v3:columns")
    for ddl in APPROVAL_TABLES.values():
        db.execute(ddl)
    for name, ddl in V3_INDEXES.items():
        if name not in INDEXES:
            db.execute(ddl)
    for name, ddl in V3_TRIGGERS.items():
        if name not in TRIGGERS:
            db.execute(ddl)
    _checkpoint(db, "v3:tables")


def _verify_v3(db: sqlite3.Connection) -> None:
    if db.execute("""SELECT 1 FROM approval_requests a JOIN runs r ON r.id=a.run_id
       LEFT JOIN approval_slots s ON s.run_id=a.run_id
       JOIN channel_bindings c ON c.id=r.origin_instance
       WHERE a.scope_id!=c.scope_id OR a.conversation_id!=r.conversation_id
       OR (s.run_id IS NULL AND r.phase!='approval_recorded')
       OR (s.run_id IS NOT NULL AND
           (s.scope_id!=a.scope_id OR s.conversation_id!=a.conversation_id))
       OR (a.ready_at IS NULL)!=(a.settled_native_anchor IS NULL)
       OR (a.ready_at IS NULL)!=(a.settled_branch_hash IS NULL) LIMIT 1""").fetchone():
        raise SchemaFailure()
    _checkpoint(db, "v3:verified")


def migrate(
    db: sqlite3.Connection,
    binding: LegacyBinding,
    scope: ServiceScope | None,
    *,
    adopt_legacy_scope: bool = False,
) -> None:
    encoded = json.dumps([1, *binding], separators=(",", ":"))
    db.execute("BEGIN IMMEDIATE")
    try:
        tables = _objects(db, "table")
        meta = dict(db.execute("SELECT key,value FROM meta")) if "meta" in tables else {}
        version = meta.get("platform_schema")
        existing = _known(db, version)
        if existing and meta.get("binding") != encoded:
            raise BindingMismatch()
        _checkpoint(db, "validated")
        if version in {"2", "3"}:
            _scope(db, encoded, binding, scope, adopt_legacy_scope)
            _verify(db)
            if version == "2":
                _upgrade_v3(db)
            _verify_v3(db)
            if version == "2":
                db.execute("INSERT OR REPLACE INTO meta VALUES('platform_schema','3')")
                _checkpoint(db, "versioned")
            db.execute("COMMIT")
            return
        # Rebuild only known V1 tables. Base ledgers and alias sequence remain untouched.
        sequences = dict(db.execute("SELECT name,seq FROM sqlite_sequence")) if existing else {}
        moved = [name for name in LEGACY_COLUMNS if name in tables]
        for name in moved:
            db.execute(f"ALTER TABLE {name} RENAME TO _v1_{name}")
        for name in ("events_status", "timers_due", "runs_status"):
            db.execute(f"DROP INDEX IF EXISTS {name}")
        _checkpoint(db, "renamed")
        for name, ddl in V2_TABLES.items():
            if name not in {"meta", "requests", "session_numbers"} or not existing:
                db.execute(ddl)
        if not existing:
            db.execute("INSERT INTO meta VALUES('binding',?)", (encoded,))
        _bootstrap(db, encoded, binding, scope)
        _checkpoint(db, "created")
        for name in moved:
            columns = LEGACY_COLUMNS[name]
            count = db.execute(f"SELECT COUNT(*) FROM _v1_{name}").fetchone()[0]
            db.execute(f"INSERT INTO {name}({columns}) SELECT {columns} FROM _v1_{name}")
            if (
                db.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] != count
                or db.execute(
                    f"SELECT {columns} FROM _v1_{name} EXCEPT SELECT {columns} FROM {name}"
                ).fetchone()
            ):
                raise SchemaFailure()
            _checkpoint(db, "copied:" + name)
        for name in moved:
            db.execute(f"DROP TABLE _v1_{name}")
            if name in {"events", "timers", "runs"}:
                db.execute("DELETE FROM sqlite_sequence WHERE name=?", (name,))
                if name in sequences:
                    db.execute("INSERT INTO sqlite_sequence VALUES(?,?)", (name, sequences[name]))
        _receipts(db)
        for ddl in INDEXES.values():
            db.execute(ddl)
        for ddl in TRIGGERS.values():
            db.execute(ddl)
        _checkpoint(db, "backfilled")
        _verify(db)
        _upgrade_v3(db)
        _verify_v3(db)
        _checkpoint(db, "verified")
        db.execute("INSERT OR REPLACE INTO meta VALUES('platform_schema','3')")
        _checkpoint(db, "versioned")
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
