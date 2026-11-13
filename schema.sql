CREATE TABLE IF NOT EXISTS task_lists (
  id TEXT PRIMARY KEY,
  google_id TEXT UNIQUE,
  title TEXT NOT NULL,
  updated_at TEXT,
  deleted INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  google_id TEXT UNIQUE,
  task_list_id TEXT NOT NULL,
  title TEXT NOT NULL,
  notes TEXT,
  due TEXT,
  status TEXT NOT NULL DEFAULT 'needsAction',
  parent TEXT,
  position TEXT,
  updated_at TEXT NOT NULL,
  google_updated_at TEXT,
  deleted INTEGER NOT NULL DEFAULT 0,
  local_dirty INTEGER NOT NULL DEFAULT 1,
  FOREIGN KEY(task_list_id) REFERENCES task_lists(id)
);

CREATE TABLE IF NOT EXISTS pending_ops (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  op_key TEXT NOT NULL UNIQUE,
  entity_type TEXT NOT NULL,
  entity_id TEXT NOT NULL,
  action TEXT NOT NULL,
  payload TEXT NOT NULL,
  created_at TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at REAL NOT NULL DEFAULT 0,
  last_error TEXT
);

CREATE TABLE IF NOT EXISTS oauth_state (
  state TEXT PRIMARY KEY,
  expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
