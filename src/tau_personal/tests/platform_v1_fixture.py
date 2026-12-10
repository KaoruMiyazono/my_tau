"""Independent old-schema/record fixtures, always under disposable test roots."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import cast

BINDING = (123, 7, 7, "synthetic-workspace")
T0 = "2026-03-27T07:00:00.000000+00:00"
T1 = "2026-03-27T08:00:00.000000+00:00"


def encoded(binding: tuple[int, int, int, str] = BINDING) -> str:
    return json.dumps([1, *binding], separators=(",", ":"))


def make_v1(path: Path, *, full: bool = True, marker: bool = False) -> None:
    db = sqlite3.connect(path)
    try:
        db.executescript(
            Path(__file__).with_name("fixtures").joinpath("platform_v1.sql").read_text()
        )
        db.executemany(
            "INSERT INTO meta VALUES(?,?)",
            [
                ("binding", encoded()),
                ("offset", "51"),
                ("current_session", "old-main"),
                ("patrol_session", "old-patrol"),
            ],
        )
        if marker:
            db.execute("INSERT INTO meta VALUES('platform_schema','1')")
        for mid, kind, text, status in [
            (7, "watch", "", "succeeded"),
            (8, "prompt", "synthetic old input", "event"),
            (9, "health", "", "accepted"),
            (10, "prompt", "old running", "running"),
        ]:
            digest = hashlib.sha256((kind + "\0" + text).encode()).hexdigest()
            db.execute("INSERT INTO requests VALUES(?,?,?,?)", (mid, digest, kind, status))
        db.execute("INSERT INTO session_numbers VALUES(7,'old-main')")
        db.execute("INSERT INTO session_numbers VALUES(20,'deleted-alias')")
        db.execute("DELETE FROM session_numbers WHERE number=20")
        for ident, status in enumerate(
            ("pending", "sending", "sent", "failed", "uncertain", "obsolete", "cancelled"), 1
        ):
            db.execute(
                "INSERT INTO outbox VALUES(?,?,0,?,?,2,123.25)",
                (ident, f"old:{ident}", "synthetic old body", status),
            )
        if full:
            for ident, status in enumerate(
                ("pending", "claimed", "done", "failed", "cancelled"), 1
            ):
                payload = '{"text":"synthetic old input"}' if ident == 1 else "{}"
                db.execute(
                    "INSERT INTO events VALUES(?,?,?,?,?,?,?,?)",
                    (
                        ident,
                        T0,
                        "telegram",
                        f"telegram:{8 if ident == 1 else 20 + ident}",
                        "main",
                        "prompt",
                        payload,
                        status,
                    ),
                )
            db.execute(
                "INSERT INTO events VALUES(99,?,'timer','deleted-timer',"
                "'main','timer','{}','done')",
                (T0,),
            )
            db.execute("DELETE FROM events WHERE id=99")
            for ident, status in enumerate(("pending", "fired", "cancelled"), 1):
                db.execute(
                    "INSERT INTO timers VALUES(?,?,?,'main',?,?,?,'',0,'','')",
                    (ident, T0, T1, "synthetic old task", f"key:{ident}", status),
                )
            db.execute("UPDATE sqlite_sequence SET seq=200 WHERE name='timers'")
            db.execute(
                "INSERT INTO runs VALUES(1,'telegram','main',?,'','running','[2]',"
                "'SYNTHETIC_RESERVED_CALL','SYNTHETIC_RESERVED_HASH')",
                (T0,),
            )
            db.execute(
                "INSERT INTO runs VALUES(2,'telegram','main',?,?,'done','[3]','','')", (T0, T1)
            )
            db.execute("UPDATE sqlite_sequence SET seq=300 WHERE name='runs'")
        else:
            for name in ("events", "timers", "runs"):
                db.execute(f"DROP TABLE {name}")
        db.commit()
    finally:
        db.close()


def dump(path: Path) -> dict[str, list[tuple[object, ...]]]:
    db = sqlite3.connect(path)
    try:
        result: dict[str, list[tuple[object, ...]]] = {
            "schema": cast(
                list[tuple[object, ...]],
                db.execute(
                    "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
                ).fetchall(),
            )
        }
        tables = [
            str(row[0]) for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        for name in tables:
            result[name] = cast(
                list[tuple[object, ...]],
                db.execute(f'SELECT * FROM "{name}" ORDER BY 1').fetchall(),
            )
        return result
    finally:
        db.close()
