"""Known V1 definitions and V2 DDL. No implicit script commits."""

DEFAULT_INSTANCE = "telegram:primary"
DEFAULT_CONVERSATION = "legacy:main"
DEFAULT_ROUTE = "legacy:reply"

V1_TABLES = {
    "meta": "CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)",
    "requests": """CREATE TABLE requests(id INTEGER PRIMARY KEY,digest TEXT NOT NULL,
      kind TEXT NOT NULL,status TEXT NOT NULL)""",
    "session_numbers": """CREATE TABLE session_numbers(number INTEGER PRIMARY KEY AUTOINCREMENT,
      native_id TEXT NOT NULL UNIQUE)""",
    "outbox": """CREATE TABLE outbox(id INTEGER PRIMARY KEY,group_key TEXT NOT NULL,
      part INTEGER NOT NULL,text TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',
      attempts INTEGER NOT NULL DEFAULT 0,not_before REAL NOT NULL DEFAULT 0,
      UNIQUE(group_key,part))""",
    "events": """CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT,
      received_at TEXT NOT NULL,source TEXT NOT NULL CHECK(source IN ('telegram','timer')),
      external_id TEXT NOT NULL,session_mode TEXT NOT NULL DEFAULT 'main'
      CHECK(session_mode IN ('main','isolated')),kind TEXT NOT NULL,payload TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending'
      CHECK(status IN ('pending','claimed','done','failed','cancelled')),
      UNIQUE(source,external_id))""",
    "timers": """CREATE TABLE timers(id INTEGER PRIMARY KEY AUTOINCREMENT,
      created_at TEXT NOT NULL,due_at TEXT NOT NULL,session_mode TEXT NOT NULL DEFAULT 'main'
      CHECK(session_mode IN ('main','isolated')),note TEXT NOT NULL,
      idempotency_key TEXT NOT NULL UNIQUE,status TEXT NOT NULL DEFAULT 'pending'
      CHECK(status IN ('pending','fired','cancelled')),repeat TEXT NOT NULL DEFAULT ''
      CHECK(repeat IN ('','daily','weekdays','interval')),
      interval_minutes INTEGER NOT NULL DEFAULT 0,
      local_time TEXT NOT NULL DEFAULT '',zone TEXT NOT NULL DEFAULT '')""",
    "runs": """CREATE TABLE runs(id INTEGER PRIMARY KEY AUTOINCREMENT,
      source TEXT NOT NULL CHECK(source IN ('telegram','timer')),
      session_mode TEXT NOT NULL DEFAULT 'main' CHECK(session_mode IN ('main','isolated')),
      started_at TEXT NOT NULL,ended_at TEXT NOT NULL DEFAULT '',
      status TEXT NOT NULL DEFAULT 'running',event_ids TEXT NOT NULL,
      pending_call TEXT NOT NULL DEFAULT '',pending_hash TEXT NOT NULL DEFAULT '')""",
}
LEGACY_COLUMNS = {
    "events": "id,received_at,source,external_id,session_mode,kind,payload,status",
    "timers": (
        "id,created_at,due_at,session_mode,note,idempotency_key,status,repeat,"
        "interval_minutes,local_time,zone"
    ),
    "runs": "id,source,session_mode,started_at,ended_at,status,event_ids,pending_call,pending_hash",
    "outbox": "id,group_key,part,text,status,attempts,not_before",
}
EVENT_COLUMNS = LEGACY_COLUMNS["events"] + ",origin_instance,conversation_id,route_id,parent_run_id"
TIMER_COLUMNS = LEGACY_COLUMNS["timers"] + ",origin_instance,conversation_id,route_id"
V2_TABLES = {
    **{name: V1_TABLES[name] for name in ("meta", "requests", "session_numbers")},
    "service_scope": """CREATE TABLE service_scope(
      id TEXT PRIMARY KEY,owner TEXT,workspace TEXT NOT NULL,legacy_hash TEXT NOT NULL,
      explicit INTEGER NOT NULL CHECK(explicit IN (0,1)),version INTEGER NOT NULL DEFAULT 1,
      singleton INTEGER NOT NULL DEFAULT 1 UNIQUE CHECK(singleton=1))""",
    "channel_bindings": """CREATE TABLE channel_bindings(
      id TEXT PRIMARY KEY,scope_id TEXT NOT NULL REFERENCES service_scope(id),
      kind TEXT NOT NULL CHECK(kind IN ('telegram','web')),binding_hash TEXT NOT NULL,
      version INTEGER NOT NULL DEFAULT 1)""",
    "conversations": """CREATE TABLE conversations(
      id TEXT PRIMARY KEY,instance_id TEXT NOT NULL REFERENCES channel_bindings(id),
      peer_ref TEXT NOT NULL,UNIQUE(instance_id,id),UNIQUE(instance_id,peer_ref))""",
    "reply_routes": """CREATE TABLE reply_routes(
      id TEXT PRIMARY KEY,instance_id TEXT NOT NULL,conversation_id TEXT NOT NULL,
      target_ref TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 1,
      UNIQUE(instance_id,id),UNIQUE(instance_id,conversation_id,id),
      FOREIGN KEY(instance_id,conversation_id) REFERENCES conversations(instance_id,id))""",
    "native_routes": """CREATE TABLE native_routes(
      conversation_id TEXT NOT NULL REFERENCES conversations(id),
      mode TEXT NOT NULL CHECK(mode IN ('main','isolated')),native_id TEXT,
      version INTEGER NOT NULL DEFAULT 1,PRIMARY KEY(conversation_id,mode))""",
    "native_sessions": """CREATE TABLE native_sessions(
      native_id TEXT PRIMARY KEY,conversation_id TEXT NOT NULL REFERENCES conversations(id))""",
    "source_cursors": """CREATE TABLE source_cursors(
      instance_id TEXT PRIMARY KEY REFERENCES channel_bindings(id),
      value TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 1)""",
    "ingress_receipts": """CREATE TABLE ingress_receipts(
      instance_id TEXT NOT NULL REFERENCES channel_bindings(id),external_id TEXT NOT NULL,
      digest TEXT,digest_version INTEGER NOT NULL,operation TEXT NOT NULL,status TEXT NOT NULL,
      legacy_message_id INTEGER UNIQUE,event_id INTEGER REFERENCES events(id),
      PRIMARY KEY(instance_id,external_id))""",
    "runs": f"""CREATE TABLE runs(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      source TEXT NOT NULL CHECK(source IN ('telegram','timer','web','approval')),
      session_mode TEXT NOT NULL DEFAULT 'main' CHECK(session_mode IN ('main','isolated')),
      started_at TEXT NOT NULL,ended_at TEXT NOT NULL DEFAULT '',
      status TEXT NOT NULL DEFAULT 'running',event_ids TEXT NOT NULL,
      pending_call TEXT NOT NULL DEFAULT '',pending_hash TEXT NOT NULL DEFAULT '',
      origin_instance TEXT NOT NULL DEFAULT '{DEFAULT_INSTANCE}',
      conversation_id TEXT NOT NULL DEFAULT '{DEFAULT_CONVERSATION}',
      route_id TEXT NOT NULL DEFAULT '{DEFAULT_ROUTE}',native_session_id TEXT,
      parent_run_id INTEGER REFERENCES runs(id),
      FOREIGN KEY(origin_instance,conversation_id,route_id)
      REFERENCES reply_routes(instance_id,conversation_id,id))""",
    "events": f"""CREATE TABLE events(
      id INTEGER PRIMARY KEY AUTOINCREMENT,received_at TEXT NOT NULL,
      source TEXT NOT NULL CHECK(source IN ('telegram','timer','web','approval')),
      external_id TEXT NOT NULL,
      session_mode TEXT NOT NULL DEFAULT 'main' CHECK(session_mode IN ('main','isolated')),
      kind TEXT NOT NULL,payload TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending'
      CHECK(status IN ('pending','claimed','done','failed','cancelled')),
      origin_instance TEXT NOT NULL DEFAULT '{DEFAULT_INSTANCE}',
      conversation_id TEXT NOT NULL DEFAULT '{DEFAULT_CONVERSATION}',
      route_id TEXT NOT NULL DEFAULT '{DEFAULT_ROUTE}',parent_run_id INTEGER REFERENCES runs(id),
      UNIQUE(source,origin_instance,external_id),
      FOREIGN KEY(origin_instance,conversation_id,route_id)
      REFERENCES reply_routes(instance_id,conversation_id,id))""",
    "timers": f"""CREATE TABLE timers(
      id INTEGER PRIMARY KEY AUTOINCREMENT,created_at TEXT NOT NULL,due_at TEXT NOT NULL,
      session_mode TEXT NOT NULL DEFAULT 'main' CHECK(session_mode IN ('main','isolated')),
      note TEXT NOT NULL,idempotency_key TEXT NOT NULL UNIQUE,status TEXT NOT NULL DEFAULT 'pending'
      CHECK(status IN ('pending','fired','cancelled')),repeat TEXT NOT NULL DEFAULT ''
      CHECK(repeat IN ('','daily','weekdays','interval')),
      interval_minutes INTEGER NOT NULL DEFAULT 0,
      local_time TEXT NOT NULL DEFAULT '',zone TEXT NOT NULL DEFAULT '',
      origin_instance TEXT NOT NULL DEFAULT '{DEFAULT_INSTANCE}',
      conversation_id TEXT NOT NULL DEFAULT '{DEFAULT_CONVERSATION}',
      route_id TEXT NOT NULL DEFAULT '{DEFAULT_ROUTE}',
      FOREIGN KEY(origin_instance,conversation_id,route_id)
      REFERENCES reply_routes(instance_id,conversation_id,id))""",
    "outbox": f"""CREATE TABLE outbox(
      id INTEGER PRIMARY KEY,group_key TEXT NOT NULL,part INTEGER NOT NULL,text TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,
      not_before REAL NOT NULL DEFAULT 0,
      channel_instance TEXT NOT NULL DEFAULT '{DEFAULT_INSTANCE}',
      route_id TEXT NOT NULL DEFAULT '{DEFAULT_ROUTE}',
      format TEXT NOT NULL DEFAULT 'text' CHECK(format='text'),
      UNIQUE(channel_instance,group_key,part),
      FOREIGN KEY(channel_instance,route_id) REFERENCES reply_routes(instance_id,id))""",
}
INDEXES = {
    "events_status": "CREATE INDEX events_status ON events(status,id)",
    "timers_due": "CREATE INDEX timers_due ON timers(status,due_at)",
    "runs_status": "CREATE INDEX runs_status ON runs(status,id)",
    "events_route": "CREATE INDEX events_route ON events(conversation_id,status,id)",
    "outbox_route": "CREATE INDEX outbox_route ON outbox(channel_instance,status,id)",
}
TRIGGERS = {
    "requests_receipt_insert": f"""CREATE TRIGGER requests_receipt_insert
      AFTER INSERT ON requests BEGIN
      INSERT INTO ingress_receipts(instance_id,external_id,digest,digest_version,
      operation,status,legacy_message_id)
      VALUES('{DEFAULT_INSTANCE}',CAST(NEW.id AS TEXT),NEW.digest,1,NEW.kind,NEW.status,NEW.id);
      END""",
    "requests_receipt_update": f"""CREATE TRIGGER requests_receipt_update
      AFTER UPDATE OF status ON requests BEGIN
      UPDATE ingress_receipts SET status=NEW.status
      WHERE instance_id='{DEFAULT_INSTANCE}' AND legacy_message_id=NEW.id; END""",
}
