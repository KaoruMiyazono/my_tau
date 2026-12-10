-- Frozen independent V2 SQL from committed 207d58a; never generated at test time.
CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE requests(id INTEGER PRIMARY KEY,digest TEXT NOT NULL,
      kind TEXT NOT NULL,status TEXT NOT NULL);
CREATE TABLE session_numbers(number INTEGER PRIMARY KEY AUTOINCREMENT,
      native_id TEXT NOT NULL UNIQUE);
CREATE TABLE service_scope(
      id TEXT PRIMARY KEY,owner TEXT,workspace TEXT NOT NULL,legacy_hash TEXT NOT NULL,
      explicit INTEGER NOT NULL CHECK(explicit IN (0,1)),version INTEGER NOT NULL DEFAULT 1,
      singleton INTEGER NOT NULL DEFAULT 1 UNIQUE CHECK(singleton=1));
CREATE TABLE channel_bindings(
      id TEXT PRIMARY KEY,scope_id TEXT NOT NULL REFERENCES service_scope(id),
      kind TEXT NOT NULL CHECK(kind IN ('telegram','web')),binding_hash TEXT NOT NULL,
      version INTEGER NOT NULL DEFAULT 1);
CREATE TABLE conversations(
      id TEXT PRIMARY KEY,instance_id TEXT NOT NULL REFERENCES channel_bindings(id),
      peer_ref TEXT NOT NULL,UNIQUE(instance_id,id),UNIQUE(instance_id,peer_ref));
CREATE TABLE reply_routes(
      id TEXT PRIMARY KEY,instance_id TEXT NOT NULL,conversation_id TEXT NOT NULL,
      target_ref TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 1,
      UNIQUE(instance_id,id),UNIQUE(instance_id,conversation_id,id),
      FOREIGN KEY(instance_id,conversation_id) REFERENCES conversations(instance_id,id));
CREATE TABLE native_routes(
      conversation_id TEXT NOT NULL REFERENCES conversations(id),
      mode TEXT NOT NULL CHECK(mode IN ('main','isolated')),native_id TEXT,
      version INTEGER NOT NULL DEFAULT 1,PRIMARY KEY(conversation_id,mode));
CREATE TABLE native_sessions(
      native_id TEXT PRIMARY KEY,conversation_id TEXT NOT NULL REFERENCES conversations(id));
CREATE TABLE source_cursors(
      instance_id TEXT PRIMARY KEY REFERENCES channel_bindings(id),
      value TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 1);
CREATE TABLE ingress_receipts(
      instance_id TEXT NOT NULL REFERENCES channel_bindings(id),external_id TEXT NOT NULL,
      digest TEXT,digest_version INTEGER NOT NULL,operation TEXT NOT NULL,status TEXT NOT NULL,
      legacy_message_id INTEGER UNIQUE,event_id INTEGER REFERENCES events(id),
      PRIMARY KEY(instance_id,external_id));
CREATE TABLE runs(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      source TEXT NOT NULL CHECK(source IN ('telegram','timer','web','approval')),
      session_mode TEXT NOT NULL DEFAULT 'main' CHECK(session_mode IN ('main','isolated')),
      started_at TEXT NOT NULL,ended_at TEXT NOT NULL DEFAULT '',
      status TEXT NOT NULL DEFAULT 'running',event_ids TEXT NOT NULL,
      pending_call TEXT NOT NULL DEFAULT '',pending_hash TEXT NOT NULL DEFAULT '',
      origin_instance TEXT NOT NULL DEFAULT 'telegram:primary',
      conversation_id TEXT NOT NULL DEFAULT 'legacy:main',
      route_id TEXT NOT NULL DEFAULT 'legacy:reply',native_session_id TEXT,
      parent_run_id INTEGER REFERENCES runs(id),
      FOREIGN KEY(origin_instance,conversation_id,route_id)
      REFERENCES reply_routes(instance_id,conversation_id,id));
CREATE TABLE events(
      id INTEGER PRIMARY KEY AUTOINCREMENT,received_at TEXT NOT NULL,
      source TEXT NOT NULL CHECK(source IN ('telegram','timer','web','approval')),
      external_id TEXT NOT NULL,
      session_mode TEXT NOT NULL DEFAULT 'main' CHECK(session_mode IN ('main','isolated')),
      kind TEXT NOT NULL,payload TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending'
      CHECK(status IN ('pending','claimed','done','failed','cancelled')),
      origin_instance TEXT NOT NULL DEFAULT 'telegram:primary',
      conversation_id TEXT NOT NULL DEFAULT 'legacy:main',
      route_id TEXT NOT NULL DEFAULT 'legacy:reply',parent_run_id INTEGER REFERENCES runs(id),
      UNIQUE(source,origin_instance,external_id),
      FOREIGN KEY(origin_instance,conversation_id,route_id)
      REFERENCES reply_routes(instance_id,conversation_id,id));
CREATE TABLE timers(
      id INTEGER PRIMARY KEY AUTOINCREMENT,created_at TEXT NOT NULL,due_at TEXT NOT NULL,
      session_mode TEXT NOT NULL DEFAULT 'main' CHECK(session_mode IN ('main','isolated')),
      note TEXT NOT NULL,idempotency_key TEXT NOT NULL UNIQUE,status TEXT NOT NULL DEFAULT 'pending'
      CHECK(status IN ('pending','fired','cancelled')),repeat TEXT NOT NULL DEFAULT ''
      CHECK(repeat IN ('','daily','weekdays','interval')),
      interval_minutes INTEGER NOT NULL DEFAULT 0,
      local_time TEXT NOT NULL DEFAULT '',zone TEXT NOT NULL DEFAULT '',
      origin_instance TEXT NOT NULL DEFAULT 'telegram:primary',
      conversation_id TEXT NOT NULL DEFAULT 'legacy:main',
      route_id TEXT NOT NULL DEFAULT 'legacy:reply',
      FOREIGN KEY(origin_instance,conversation_id,route_id)
      REFERENCES reply_routes(instance_id,conversation_id,id));
CREATE TABLE outbox(
      id INTEGER PRIMARY KEY,group_key TEXT NOT NULL,part INTEGER NOT NULL,text TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,
      not_before REAL NOT NULL DEFAULT 0,
      channel_instance TEXT NOT NULL DEFAULT 'telegram:primary',
      route_id TEXT NOT NULL DEFAULT 'legacy:reply',
      format TEXT NOT NULL DEFAULT 'text' CHECK(format='text'),
      UNIQUE(channel_instance,group_key,part),
      FOREIGN KEY(channel_instance,route_id) REFERENCES reply_routes(instance_id,id));
CREATE INDEX events_status ON events(status,id);
CREATE INDEX timers_due ON timers(status,due_at);
CREATE INDEX runs_status ON runs(status,id);
CREATE INDEX events_route ON events(conversation_id,status,id);
CREATE INDEX outbox_route ON outbox(channel_instance,status,id);
CREATE TRIGGER requests_receipt_insert
      AFTER INSERT ON requests BEGIN
      INSERT INTO ingress_receipts(instance_id,external_id,digest,digest_version,
      operation,status,legacy_message_id)
      VALUES('telegram:primary',CAST(NEW.id AS TEXT),NEW.digest,1,NEW.kind,NEW.status,NEW.id);
      END;
CREATE TRIGGER requests_receipt_update
      AFTER UPDATE OF status ON requests BEGIN
      UPDATE ingress_receipts SET status=NEW.status
      WHERE instance_id='telegram:primary' AND legacy_message_id=NEW.id; END;
