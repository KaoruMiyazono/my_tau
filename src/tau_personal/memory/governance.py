"""Transactional mutation primitives; no channel, model, or presentation policy."""

import json
import sqlite3
from dataclasses import asdict
from datetime import UTC, datetime

from .models import MemoryCode, MemoryFailure, Mutation, MutationResult, positive, text

RULE_LIMIT = 8000


def rules_text(conn: sqlite3.Connection) -> str:
    return "## Learned rules\n\n" + "".join(
        f"- {row[0]}\n" for row in conn.execute("SELECT rule FROM rules ORDER BY id")
    )


def normalize(request: Mutation) -> Mutation:
    if not isinstance(request, Mutation) or not all(
        isinstance(value, str)
        for value in (
            request.action,
            request.kind,
            request.subject,
            request.content,
            request.category,
        )
    ):
        raise MemoryFailure(MemoryCode.INVALID)
    if request.action not in {
        "save",
        "update",
        "delete",
        "propose_rule",
        "confirm_rule",
        "cancel_rule",
        "set_recall",
    }:
        raise MemoryFailure(MemoryCode.INVALID)
    if request.action != "set_recall" and (request.category or request.recall_allowed):
        raise MemoryFailure(MemoryCode.INVALID)
    if request.kind not in {"fact", "episode", "rule"}:
        raise MemoryFailure(MemoryCode.INVALID)
    if request.version is not None:
        positive(request.version)
    if request.action == "set_recall":
        if (
            request.kind == "rule"
            or type(request.recall_allowed) is not bool
            or request.category not in {"preference", "project", "background", "unreviewed"}
            or request.recall_allowed
            and request.category == "unreviewed"
            or request.version is None
        ):
            raise MemoryFailure(MemoryCode.INVALID)
        return Mutation(
            "set_recall",
            kind=request.kind,
            id=positive(request.id),
            version=request.version,
            category=request.category,
            recall_allowed=request.recall_allowed,
        )
    if request.action == "save":
        if request.kind != "fact":
            raise MemoryFailure(MemoryCode.INVALID)
        return Mutation(
            "save", subject=text(request.subject, 256).lower(), content=text(request.content)
        )
    if request.action == "update":
        if request.kind != "fact":
            raise MemoryFailure(MemoryCode.INVALID)
        return Mutation(
            "update",
            id=positive(request.id),
            version=request.version,
            subject=text(request.subject, 256).lower() if request.subject else "",
            content=text(request.content),
        )
    if request.action == "delete":
        if request.kind == "rule":
            raise MemoryFailure(MemoryCode.INVALID)
        return Mutation(
            "delete", kind=request.kind, id=positive(request.id), version=request.version
        )
    if request.kind != "rule":
        raise MemoryFailure(MemoryCode.INVALID)
    if request.action == "propose_rule":
        rule = text(request.content, 2000)
        if len(rule.splitlines()) != 1 or any(ord(char) < 32 for char in rule):
            raise MemoryFailure(MemoryCode.INVALID)
        return Mutation("propose_rule", kind="rule", content=rule)
    return Mutation(request.action, kind="rule", id=positive(request.id))


def apply(conn: sqlite3.Connection, request: Mutation) -> MutationResult:
    # Import narrow helpers lazily to avoid a second, divergent normalization path.
    from .service import _hash, _insert_fact

    action, kind, id = request.action, request.kind, request.id
    if action == "set_recall":
        from .privacy import sensitive

        table = "facts" if kind == "fact" else "episodes"
        row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (id,)).fetchone()
        version = row["version"] if row and kind == "fact" else 1
        if row is None or version != request.version:
            raise MemoryFailure(MemoryCode.CONFLICT)
        body = (row["subject"] + " " + row["content"]) if kind == "fact" else row["summary"]
        if request.recall_allowed and sensitive(body):
            raise MemoryFailure(MemoryCode.INVALID)
        content_key = row["content_key"] if kind == "fact" else row["summary_key"]
        conn.execute(
            "INSERT INTO auto_policy VALUES(?,?,?,?,?,?) ON CONFLICT(kind,item_id) "
            "DO UPDATE SET version=excluded.version,content_key=excluded.content_key,"
            "category=excluded.category,allowed=excluded.allowed",
            (kind, id, version, content_key, request.category, int(request.recall_allowed)),
        )
        return MutationResult(action, kind, id, version, True)
    if action == "save":
        id, changed = _insert_fact(conn, request.subject, request.content, "user")
        version = conn.execute("SELECT version FROM facts WHERE id=?", (id,)).fetchone()[0]
        return MutationResult(action, kind, id, version, changed)
    if action in {"update", "delete"}:
        table = "facts" if kind == "fact" else "episodes"
        row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (id,)).fetchone()
        if row is None:
            return MutationResult(action, kind, id, 0, False)
        version = row["version"] if kind == "fact" else 1
        if request.version is not None and request.version != version:
            raise MemoryFailure(MemoryCode.CONFLICT)
        if action == "update":
            subject = request.subject or row["subject"]
            if (subject, request.content) == (row["subject"], row["content"]):
                return MutationResult(action, kind, id, version, False)
            if conn.execute(
                "SELECT 1 FROM facts WHERE subject=? AND content_key=? AND id<>?",
                (subject, _hash(request.content.lower()), id),
            ).fetchone():
                raise MemoryFailure(MemoryCode.CONFLICT)
        fingerprint = (
            _hash([row["subject"], row["content"].lower().strip()])
            if kind == "fact"
            else _hash([row["happened_at"], row["summary"].lower().strip()])
        )
        conn.execute("INSERT OR IGNORE INTO suppressions VALUES(?,?)", (kind, fingerprint))
        if action == "delete":
            conn.execute(f"DELETE FROM {table} WHERE id=?", (id,))
        else:
            conn.execute(
                "DELETE FROM suppressions WHERE kind='fact' AND fingerprint=?",
                (_hash([subject, request.content.lower()]),),
            )
            conn.execute(
                "UPDATE facts SET subject=?,content=?,content_key=?,source='user',"
                "version=version+1,updated_at=? WHERE id=?",
                (
                    subject,
                    request.content,
                    _hash(request.content.lower()),
                    datetime.now(UTC).isoformat(),
                    id,
                ),
            )
            version += 1
        return MutationResult(action, kind, id, version, True)
    if action == "propose_rule":
        row = conn.execute(
            "SELECT id FROM rule_proposals WHERE rule=? AND status='pending'", (request.content,)
        ).fetchone()
        if row:
            return MutationResult(action, "proposal", row[0], 1, False)
        if (
            conn.execute("SELECT count(*) FROM rule_proposals WHERE status='pending'").fetchone()[0]
            >= 128
        ):
            raise MemoryFailure(MemoryCode.CONFLICT)
        cursor = conn.execute(
            "INSERT INTO rule_proposals(rule,status,created_at) VALUES(?,'pending',?)",
            (request.content, datetime.now(UTC).isoformat()),
        )
        return MutationResult(action, "proposal", int(cursor.lastrowid or 0), 1, True)
    row = conn.execute("SELECT * FROM rule_proposals WHERE id=?", (id,)).fetchone()
    if row is None or row["status"] == "cancelled":
        raise MemoryFailure(MemoryCode.CONFLICT)
    if row["status"] == "confirmed":
        if action != "confirm_rule":
            raise MemoryFailure(MemoryCode.CONFLICT)
        return MutationResult(action, "rule", row["rule_id"], 1, False)
    if action == "cancel_rule":
        conn.execute("UPDATE rule_proposals SET status='cancelled',rule='' WHERE id=?", (id,))
        return MutationResult(action, "proposal", id, 1, True)
    rule = row["rule"]
    existing = conn.execute("SELECT id FROM rules WHERE rule=?", (rule,)).fetchone()
    if not existing and len(rules_text(conn) + f"- {rule}\n") > RULE_LIMIT:
        raise MemoryFailure(MemoryCode.CONFLICT)
    if existing:
        rule_id = existing[0]
    else:
        cursor = conn.execute(
            "INSERT INTO rules(rule,created_at) VALUES(?,?)", (rule, datetime.now(UTC).isoformat())
        )
        rule_id = int(cursor.lastrowid or 0)
    conn.execute(
        "UPDATE rule_proposals SET status='confirmed',rule_id=?,rule='' WHERE id=?", (rule_id, id)
    )
    return MutationResult(action, "rule", rule_id, 1, True)


def receipt(data: str, *, replayed: bool) -> MutationResult:
    fields = json.loads(data)
    return MutationResult(**{**fields, "replayed": replayed})


def serialize(result: MutationResult) -> str:
    return json.dumps(asdict(result), separators=(",", ":"))
