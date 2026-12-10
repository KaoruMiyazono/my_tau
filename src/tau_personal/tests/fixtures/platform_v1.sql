-- Independent V1 fixture: original four ledgers and Always-On Step 1 schema.
CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE requests(id INTEGER PRIMARY KEY,digest TEXT NOT NULL,kind TEXT NOT NULL,status TEXT NOT NULL);
CREATE TABLE session_numbers(number INTEGER PRIMARY KEY AUTOINCREMENT,native_id TEXT NOT NULL UNIQUE);
CREATE TABLE outbox(id INTEGER PRIMARY KEY,group_key TEXT NOT NULL,part INTEGER NOT NULL,
 text TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,
 not_before REAL NOT NULL DEFAULT 0,UNIQUE(group_key,part));
CREATE TABLE events(
 id INTEGER PRIMARY KEY AUTOINCREMENT, received_at TEXT NOT NULL,
 source TEXT NOT NULL CHECK(source IN ('telegram','timer')), external_id TEXT NOT NULL,
 session_mode TEXT NOT NULL DEFAULT 'main' CHECK(session_mode IN ('main','isolated')),
 kind TEXT NOT NULL, payload TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending'
 CHECK(status IN ('pending','claimed','done','failed','cancelled')),
 UNIQUE(source,external_id));
CREATE INDEX events_status ON events(status,id);
CREATE TABLE timers(
 id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,due_at TEXT NOT NULL,
 session_mode TEXT NOT NULL DEFAULT 'main' CHECK(session_mode IN ('main','isolated')),
 note TEXT NOT NULL,idempotency_key TEXT NOT NULL UNIQUE,
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','fired','cancelled')),
 repeat TEXT NOT NULL DEFAULT '' CHECK(repeat IN ('','daily','weekdays','interval')),
 interval_minutes INTEGER NOT NULL DEFAULT 0,
 local_time TEXT NOT NULL DEFAULT '',zone TEXT NOT NULL DEFAULT '');
CREATE INDEX timers_due ON timers(status,due_at);
CREATE TABLE runs(
 id INTEGER PRIMARY KEY AUTOINCREMENT,source TEXT NOT NULL CHECK(source IN ('telegram','timer')),
 session_mode TEXT NOT NULL DEFAULT 'main' CHECK(session_mode IN ('main','isolated')),
 started_at TEXT NOT NULL,ended_at TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL DEFAULT 'running',
 event_ids TEXT NOT NULL,pending_call TEXT NOT NULL DEFAULT '',
 pending_hash TEXT NOT NULL DEFAULT '');
CREATE INDEX runs_status ON runs(status,id);
