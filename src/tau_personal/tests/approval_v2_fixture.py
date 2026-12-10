"""Populate independent committed V2 SQL, not current V3 DDL or a downgrade routine."""

import hashlib
import json
import sqlite3
from pathlib import Path

from tau_personal.tests.approval_p4_fixture import BINDING, T0


def make_v2(path: Path) -> None:
    db = sqlite3.connect(path)
    try:
        db.executescript(
            Path(__file__).with_name("fixtures").joinpath("platform_v2.sql").read_text()
        )
        binding = json.dumps([1, *BINDING], separators=(",", ":"))
        digest = hashlib.sha256(binding.encode()).hexdigest()
        db.executemany(
            "INSERT INTO meta VALUES(?,?)",
            [
                ("binding", binding),
                ("platform_schema", "2"),
                ("offset", "51"),
                ("current_session", "old-native"),
            ],
        )
        db.execute(
            "INSERT INTO service_scope(id,owner,workspace,legacy_hash,explicit) VALUES(?,?,?,?,1)",
            ("synthetic-scope", "synthetic-owner", str(Path(BINDING[3]).resolve()), digest),
        )
        db.execute(
            "INSERT INTO channel_bindings(id,scope_id,kind,binding_hash) VALUES(?,?,?,?)",
            ("telegram:primary", "synthetic-scope", "telegram", digest),
        )
        db.execute("INSERT INTO conversations VALUES('legacy:main','telegram:primary','7')")
        db.execute(
            "INSERT INTO reply_routes(id,instance_id,conversation_id,target_ref) "
            "VALUES('legacy:reply','telegram:primary','legacy:main','7')"
        )
        db.execute("INSERT INTO source_cursors(instance_id,value) VALUES('telegram:primary','51')")
        db.execute("INSERT INTO native_sessions VALUES('old-native','legacy:main')")
        db.execute(
            "INSERT INTO native_routes(conversation_id,mode,native_id) "
            "VALUES('legacy:main','main','old-native')"
        )
        db.execute(
            "INSERT INTO native_routes(conversation_id,mode) VALUES('legacy:main','isolated')"
        )
        db.execute("INSERT INTO session_numbers VALUES(41,'old-native')")
        db.execute("INSERT INTO requests VALUES(10,'synthetic-digest','prompt','event')")
        db.execute(
            "INSERT INTO events(id,received_at,source,external_id,kind,payload,status) "
            "VALUES(9,?,'telegram','custom-v2','prompt',?,'claimed')",
            (T0, '{"text":"synthetic 汉字"}'),
        )
        db.execute(
            "INSERT INTO runs(id,source,session_mode,started_at,event_ids,pending_call,"
            "pending_hash,native_session_id) "
            "VALUES(31,'telegram','main',?,'[9]','SYNTHETIC_RESERVED','SYNTHETIC_HASH','old-native')",
            (T0,),
        )
        db.execute(
            "INSERT INTO outbox(id,group_key,part,text,status,attempts) "
            "VALUES(22,'synthetic',0,'synthetic body','sending',2)"
        )
        db.execute("UPDATE sqlite_sequence SET seq=200 WHERE name='runs'")
        db.commit()
    finally:
        db.close()
