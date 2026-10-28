"""Poke-compatible Google Tasks MCP server.

The service intentionally uses only Python's standard library so it can run on
Render without a checked-in credential file or a fragile dependency install.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable


LOG = logging.getLogger("poke_tasks")
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_TASKS_URL = "https://tasks.googleapis.com/tasks/v1"
TASKS_SCOPE = "https://www.googleapis.com/auth/tasks"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def json_bytes(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def safe_error(value: Any, fallback: str = "Google API request failed") -> str:
    """Return a short error without ever including credentials or auth codes."""
    text = str(value or fallback)
    for secret_name in ("GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN", "MCP_BEARER_TOKEN", "MCP_AUTH_TOKEN"):
        secret = os.getenv(secret_name)
        if secret:
            text = text.replace(secret, "[redacted]")
    return text[:500]


class AppError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class GoogleError(AppError):
    pass


class RetryableGoogleError(GoogleError):
    pass


class Database:
    def __init__(self, path: str):
        if path != ":memory:":
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.executescript(
                """
                PRAGMA foreign_keys = ON;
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
                """
            )
            self.conn.commit()

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def _commit(self) -> None:
        self.conn.commit()

    def get_setting(self, key: str) -> str | None:
        with self.lock:
            row = self._one("SELECT value FROM settings WHERE key=?", (key,))
            return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self.lock:
            self.conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
            self._commit()

    def save_oauth_state(self, state: str, expires_at: float) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM oauth_state WHERE expires_at < ?", (time.time(),))
            self.conn.execute("INSERT INTO oauth_state(state,expires_at) VALUES(?,?)", (state, expires_at))
            self._commit()

    def consume_oauth_state(self, state: str) -> bool:
        with self.lock:
            row = self._one("SELECT expires_at FROM oauth_state WHERE state=?", (state,))
            self.conn.execute("DELETE FROM oauth_state WHERE state=?", (state,))
            self._commit()
            return bool(row and float(row["expires_at"]) >= time.time())

    @staticmethod
    def _task_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "google_id": row["google_id"],
            "task_list_id": row["task_list_id"],
            "title": row["title"],
            "notes": row["notes"] or "",
            "due": row["due"],
            "status": row["status"],
            "parent": row["parent"],
            "position": row["position"],
            "updated_at": row["updated_at"],
            "google_updated_at": row["google_updated_at"],
            "deleted": bool(row["deleted"]),
            "local_dirty": bool(row["local_dirty"]),
        }

    def list_task_lists(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self._all("SELECT * FROM task_lists WHERE deleted=0 ORDER BY title COLLATE NOCASE")
            return [dict(row) for row in rows]

    def get_task_list(self, list_id: str) -> dict[str, Any] | None:
        with self.lock:
            row = self._one("SELECT * FROM task_lists WHERE id=? AND deleted=0", (list_id,))
            return dict(row) if row else None

    def upsert_task_list(self, google_id: str, title: str, updated_at: str | None) -> None:
        with self.lock:
            self.conn.execute(
                """INSERT INTO task_lists(id,google_id,title,updated_at,deleted) VALUES(?,?,?,?,0)
                   ON CONFLICT(id) DO UPDATE SET google_id=excluded.google_id,title=excluded.title,
                   updated_at=excluded.updated_at,deleted=0""",
                (google_id, google_id, title, updated_at),
            )
            self._commit()

    def create_local_task(self, task_list_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        task_id = "local_" + uuid.uuid4().hex
        now = utc_now()
        with self.lock:
            self.conn.execute(
                """INSERT INTO tasks(id,task_list_id,title,notes,due,status,parent,position,updated_at,deleted,local_dirty)
                   VALUES(?,?,?,?,?,?,?,?,?,0,1)""",
                (task_id, task_list_id, fields["title"], fields.get("notes", ""), fields.get("due"),
                 fields.get("status", "needsAction"), fields.get("parent"), fields.get("position"), now),
            )
            self._commit()
            task = self._one("SELECT * FROM tasks WHERE id=?", (task_id,))
            assert task
            return self._task_dict(task)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self.lock:
            row = self._one("SELECT * FROM tasks WHERE id=?", (task_id,))
            return self._task_dict(row) if row else None

    def list_tasks(self, task_list_id: str, include_completed: bool, include_deleted: bool = False) -> list[dict[str, Any]]:
        with self.lock:
            sql = "SELECT * FROM tasks WHERE task_list_id=?"
            params: list[Any] = [task_list_id]
            if not include_deleted:
                sql += " AND deleted=0"
            if not include_completed:
                sql += " AND status != 'completed'"
            sql += " ORDER BY CASE WHEN status='completed' THEN 1 ELSE 0 END, position, updated_at"
            return [self._task_dict(row) for row in self._all(sql, tuple(params))]

    def update_task(self, task_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        allowed = {"title", "notes", "due", "status", "parent", "position"}
        changes = {key: value for key, value in fields.items() if key in allowed}
        if not changes:
            task = self.get_task(task_id)
            if not task:
                raise AppError("Task not found", 404)
            return task
        changes["updated_at"] = utc_now()
        changes["local_dirty"] = 1
        with self.lock:
            if not self._one("SELECT id FROM tasks WHERE id=?", (task_id,)):
                raise AppError("Task not found", 404)
            assignments = ",".join(f"{key}=?" for key in changes)
            self.conn.execute(f"UPDATE tasks SET {assignments} WHERE id=?", (*changes.values(), task_id))
            self._commit()
            task = self._one("SELECT * FROM tasks WHERE id=?", (task_id,))
            assert task
            return self._task_dict(task)

    def mark_deleted(self, task_id: str) -> dict[str, Any]:
        with self.lock:
            if not self._one("SELECT id FROM tasks WHERE id=?", (task_id,)):
                raise AppError("Task not found", 404)
            self.conn.execute("UPDATE tasks SET deleted=1,local_dirty=1,updated_at=? WHERE id=?", (utc_now(), task_id))
            self._commit()
            task = self._one("SELECT * FROM tasks WHERE id=?", (task_id,))
            assert task
            return self._task_dict(task)

    def set_google_id(self, task_id: str, google_id: str, google_updated_at: str | None) -> None:
        with self.lock:
            self.conn.execute("UPDATE tasks SET google_id=?,google_updated_at=? WHERE id=?", (google_id, google_updated_at, task_id))
            self._commit()

    def mark_synced(self, task_id: str, google_updated_at: str | None = None) -> None:
        with self.lock:
            self.conn.execute("UPDATE tasks SET local_dirty=0,google_updated_at=COALESCE(?,google_updated_at) WHERE id=?", (google_updated_at, task_id))
            self._commit()

    def find_by_google_id(self, google_id: str) -> dict[str, Any] | None:
        with self.lock:
            row = self._one("SELECT * FROM tasks WHERE google_id=?", (google_id,))
            return self._task_dict(row) if row else None

    def upsert_remote_task(self, list_id: str, remote: dict[str, Any]) -> dict[str, Any]:
        google_id = remote.get("id")
        if not google_id:
            raise AppError("Google returned a task without an id", 502)
        with self.lock:
            row = self._one("SELECT * FROM tasks WHERE google_id=?", (google_id,))
            # A dirty row has a local pending write; local changes win until queued writes finish.
            if row and row["local_dirty"]:
                return self._task_dict(row)
            task_id = row["id"] if row else "local_" + uuid.uuid4().hex
            values = (
                task_id, google_id, list_id, remote.get("title", ""), remote.get("notes", ""),
                remote.get("due"), remote.get("status", "needsAction"), remote.get("parent"),
                remote.get("position"), remote.get("updated", utc_now()), remote.get("updated"), 0, 0,
            )
            self.conn.execute(
                """INSERT INTO tasks(id,google_id,task_list_id,title,notes,due,status,parent,position,updated_at,google_updated_at,deleted,local_dirty)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,0,0)
                   ON CONFLICT(google_id) DO UPDATE SET task_list_id=excluded.task_list_id,title=excluded.title,
                   notes=excluded.notes,due=excluded.due,status=excluded.status,parent=excluded.parent,
                   position=excluded.position,updated_at=excluded.updated_at,google_updated_at=excluded.google_updated_at,
                   deleted=0,local_dirty=0""",
                values,
            )
            self._commit()
            current = self._one("SELECT * FROM tasks WHERE google_id=?", (google_id,))
            assert current
            return self._task_dict(current)

    def queue_op(self, task: dict[str, Any], action: str) -> None:
        op_key = f"{action}:task:{task['id']}"
        payload = json.dumps(task, separators=(",", ":"))
        with self.lock:
            self.conn.execute(
                """INSERT INTO pending_ops(op_key,entity_type,entity_id,action,payload,created_at,next_attempt_at)
                   VALUES(?,?,?,?,?,?,0)
                   ON CONFLICT(op_key) DO UPDATE SET payload=excluded.payload,next_attempt_at=0,last_error=NULL""",
                (op_key, "task", task["id"], action, payload, utc_now()),
            )
            self._commit()

    def pending_ops(self, force: bool = False) -> list[dict[str, Any]]:
        with self.lock:
            sql = "SELECT * FROM pending_ops"
            params: tuple[Any, ...] = ()
            if not force:
                sql += " WHERE next_attempt_at <= ?"
                params = (time.time(),)
            sql += " ORDER BY id"
            return [dict(row) for row in self._all(sql, params)]

    def delete_op(self, op_id: int) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM pending_ops WHERE id=?", (op_id,))
            self._commit()

    def fail_op(self, op_id: int, attempts: int, error: str) -> None:
        delay = min(300, 2 ** min(attempts, 8))
        with self.lock:
            self.conn.execute("UPDATE pending_ops SET attempts=?,next_attempt_at=?,last_error=? WHERE id=?", (attempts, time.time() + delay, safe_error(error), op_id))
            self._commit()

    def pending_count(self) -> int:
        with self.lock:
            row = self._one("SELECT COUNT(*) AS n FROM pending_ops")
            return int(row["n"])


@dataclass
class Config:
    mcp_token: str | None
    client_id: str | None
    client_secret: str | None
    redirect_uri: str | None
    refresh_token: str | None
    db_path: str
    port: int

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            mcp_token=os.getenv("MCP_BEARER_TOKEN") or os.getenv("MCP_AUTH_TOKEN"),
            client_id=os.getenv("GOOGLE_CLIENT_ID"),
            client_secret=os.getenv("GOOGLE_CLIENT_SECRET"),
            redirect_uri=os.getenv("GOOGLE_REDIRECT_URI") or os.getenv("GOOGLE_OAUTH_REDIRECT_URI"),
            refresh_token=os.getenv("GOOGLE_REFRESH_TOKEN"),
            db_path=os.getenv("TASKS_DB_PATH", "data/tasks.db"),
            port=int(os.getenv("PORT", "10000")),
        )


class GoogleTasksClient:
    def __init__(self, config: Config, db: Database):
        self.config = config
        self.db = db
        self.access_token: str | None = None
        self.access_expires_at = 0.0
        self.lock = threading.RLock()

    def _refresh_token(self) -> str:
        refresh = self.db.get_setting("google_refresh_token") or self.config.refresh_token
        if not refresh or not self.config.client_id or not self.config.client_secret:
            raise GoogleError("Google OAuth is not configured; visit /google/oauth", 503)
        body = urllib.parse.urlencode({
            "client_id": self.config.client_id,
            "client_secret": self.config.client_secret,
            "refresh_token": refresh,
            "grant_type": "refresh_token",
        }).encode()
        request = urllib.request.Request(GOOGLE_TOKEN_URL, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 401):
                raise GoogleError("Google refresh token or OAuth client credentials are invalid; visit /google/oauth", 401) from None
            raise RetryableGoogleError(f"Google token refresh failed (HTTP {exc.code})", 503) from None
        except (urllib.error.URLError, TimeoutError):
            raise RetryableGoogleError("Google token refresh timed out or is unavailable", 503) from None
        token = data.get("access_token")
        if not token:
            raise GoogleError("Google token refresh returned no access token", 502)
        self.access_token = token
        self.access_expires_at = time.time() + max(60, int(data.get("expires_in", 3600)) - 60)
        return token

    def _access_token(self) -> str:
        with self.lock:
            if self.access_token and time.time() < self.access_expires_at:
                return self.access_token
            return self._refresh_token()

    def exchange_code(self, code: str) -> dict[str, Any]:
        if not self.config.client_id or not self.config.client_secret or not self.config.redirect_uri:
            raise AppError("Google OAuth is not configured; missing client ID, client secret, or redirect URI", 503)
        body = urllib.parse.urlencode({
            "code": code,
            "client_id": self.config.client_id,
            "client_secret": self.config.client_secret,
            "redirect_uri": self.config.redirect_uri,
            "grant_type": "authorization_code",
        }).encode()
        request = urllib.request.Request(GOOGLE_TOKEN_URL, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 401):
                raise AppError("Google rejected the authorization code or redirect URI", 400) from None
            raise RetryableGoogleError(f"Google OAuth exchange failed (HTTP {exc.code})", 503) from None
        except (urllib.error.URLError, TimeoutError):
            raise RetryableGoogleError("Google OAuth exchange timed out or is unavailable", 503) from None
        if data.get("refresh_token"):
            self.db.set_setting("google_refresh_token", data["refresh_token"])
        if data.get("access_token"):
            self.access_token = data["access_token"]
            self.access_expires_at = time.time() + max(60, int(data.get("expires_in", 3600)) - 60)
        return {"scope": data.get("scope", TASKS_SCOPE), "has_refresh_token": bool(data.get("refresh_token"))}

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None, query: dict[str, Any] | None = None, retry_auth: bool = True) -> dict[str, Any]:
        token = self._access_token()
        url = GOOGLE_TASKS_URL + path
        if query:
            url += "?" + urllib.parse.urlencode({key: value for key, value in query.items() if value is not None})
        data = json_bytes(body) if body is not None else None
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(request, timeout=15) as response:
                    content = response.read()
                    return json.loads(content.decode("utf-8")) if content else {}
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and retry_auth:
                    with self.lock:
                        self.access_token = None
                    return self._request(method, path, body, query, retry_auth=False)
                if exc.code in (408, 429, 500, 502, 503, 504):
                    last_error = RetryableGoogleError(f"Google Tasks temporarily unavailable (HTTP {exc.code})", 503)
                    time.sleep(0.15 * (2**attempt))
                    continue
                if exc.code == 404:
                    raise GoogleError("Google task was not found", 404) from None
                raise GoogleError(f"Google Tasks request failed (HTTP {exc.code})", 502) from None
            except (urllib.error.URLError, TimeoutError) as exc:
                last_error = RetryableGoogleError("Google Tasks request timed out or is unavailable", 503)
                if attempt < 2:
                    time.sleep(0.15 * (2**attempt))
        if last_error:
            raise last_error
        raise RetryableGoogleError("Google Tasks request failed", 503)

    def list_task_lists(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        page: str | None = None
        while True:
            data = self._request("GET", "/users/@me/lists", query={"maxResults": 100, "pageToken": page})
            result.extend(data.get("items", []))
            page = data.get("nextPageToken")
            if not page:
                return result

    def list_tasks(self, google_list_id: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        page: str | None = None
        while True:
            data = self._request("GET", f"/lists/{urllib.parse.quote(google_list_id, safe='')}/tasks", query={"maxResults": 100, "showCompleted": "true", "showHidden": "true", "pageToken": page})
            result.extend(data.get("items", []))
            page = data.get("nextPageToken")
            if not page:
                return result

    def find_task_by_marker(self, google_list_id: str, marker: str) -> dict[str, Any] | None:
        for task in self.list_tasks(google_list_id):
            if marker in task.get("notes", ""):
                return task
        return None

    def create_task(self, google_list_id: str, task: dict[str, Any]) -> dict[str, Any]:
        marker = f"<!-- poke-tasks:{task['id']} -->"
        notes = task.get("notes", "") or ""
        if marker not in notes:
            notes = f"{notes}\n{marker}".strip()
        body = {"title": task["title"], "notes": notes}
        for key in ("due", "status", "parent", "position"):
            if task.get(key) is not None:
                body[key] = task[key]
        return self._request("POST", f"/lists/{urllib.parse.quote(google_list_id, safe='')}/tasks", body)

    def update_task(self, google_list_id: str, task: dict[str, Any]) -> dict[str, Any]:
        body = {"title": task["title"], "notes": task.get("notes", "") or "", "status": task.get("status", "needsAction")}
        for key in ("due", "parent", "position"):
            if task.get(key) is not None:
                body[key] = task[key]
        return self._request("PATCH", f"/lists/{urllib.parse.quote(google_list_id, safe='')}/tasks/{urllib.parse.quote(task['google_id'], safe='')}", body)

    def delete_task(self, google_list_id: str, google_task_id: str) -> None:
        self._request("DELETE", f"/lists/{urllib.parse.quote(google_list_id, safe='')}/tasks/{urllib.parse.quote(google_task_id, safe='')}")


class MCPServer:
    def __init__(self, config: Config | None = None, db: Database | None = None, google: GoogleTasksClient | Any | None = None):
        self.config = config or Config.from_env()
        self.db = db or Database(self.config.db_path)
        self.google = google or GoogleTasksClient(self.config, self.db)
        self._stop_worker = threading.Event()
        self._worker: threading.Thread | None = None

    def start_background_worker(self, interval_seconds: int = 30) -> None:
        if self._worker and self._worker.is_alive():
            return

        def worker() -> None:
            while not self._stop_worker.wait(interval_seconds):
                if self.db.pending_count():
                    self._process_pending()

        self._worker = threading.Thread(target=worker, name="tasks-sync", daemon=True)
        self._worker.start()

    def stop_background_worker(self) -> None:
        self._stop_worker.set()
        if self._worker:
            self._worker.join(timeout=2)

    @staticmethod
    def tool_definitions() -> list[dict[str, Any]]:
        return [
            {"name": "list_task_lists", "description": "List Google Tasks task lists, using the local cache if Google is unavailable.", "inputSchema": {"type": "object", "properties": {}}},
            {"name": "list_tasks", "description": "List active tasks by default; set include_completed to include completed tasks.", "inputSchema": {"type": "object", "properties": {"task_list_id": {"type": "string"}, "include_completed": {"type": "boolean"}}, "required": ["task_list_id"]}},
            {"name": "create_task", "description": "Create a task locally and synchronize it with Google Tasks when available.", "inputSchema": {"type": "object", "properties": {"task_list_id": {"type": "string"}, "title": {"type": "string"}, "notes": {"type": "string"}, "due": {"type": "string"}}, "required": ["task_list_id", "title"]}},
            {"name": "update_task", "description": "Update a task; changes are retained locally and queued if Google is unavailable.", "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}, "title": {"type": "string"}, "notes": {"type": "string"}, "due": {"type": "string"}, "status": {"type": "string"}}, "required": ["task_id"]}},
            {"name": "complete_task", "description": "Mark a task completed. Completed tasks are hidden from active lists.", "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}},
            {"name": "reopen_task", "description": "Reopen a completed task.", "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}},
            {"name": "delete_task", "description": "Delete a task locally and queue deletion in Google Tasks.", "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}},
            {"name": "sync_tasks", "description": "Push queued local changes and pull Google Tasks changes.", "inputSchema": {"type": "object", "properties": {"task_list_id": {"type": "string"}}}},
        ]

    def _auth_ok(self, headers: dict[str, str]) -> bool:
        expected = self.config.mcp_token
        if not expected:
            return False
        actual = next((value for key, value in headers.items() if key.lower() == "authorization"), "")
        scheme, _, token = actual.partition(" ")
        return scheme.lower() == "bearer" and secrets.compare_digest(token.strip(), expected)

    def _task_list_google_id(self, list_id: str) -> str:
        row = self.db.get_task_list(list_id)
        if not row:
            raise AppError("Task list not found in local cache; authorize Google and sync first", 404)
        return row.get("google_id") or row["id"]

    def _sync_remote(self, list_id: str | None = None) -> dict[str, Any]:
        lists = self.google.list_task_lists()
        for remote_list in lists:
            self.db.upsert_task_list(remote_list["id"], remote_list.get("title", ""), remote_list.get("updated"))
        selected = [list_id] if list_id else [item["id"] for item in self.db.list_task_lists()]
        pulled = 0
        for local_id in selected:
            local = self.db.get_task_list(local_id)
            if not local:
                continue
            remote_tasks = self.google.list_tasks(local.get("google_id") or local_id)
            for remote in remote_tasks:
                self.db.upsert_remote_task(local_id, remote)
                pulled += 1
        return {"pulled": pulled, "lists": len(lists)}

    def _process_pending(self, force: bool = False) -> dict[str, Any]:
        pushed = 0
        errors: list[dict[str, Any]] = []
        for op in self.db.pending_ops(force=force):
            task = self.db.get_task(op["entity_id"])
            if not task:
                self.db.delete_op(op["id"])
                continue
            try:
                local_list = self.db.get_task_list(task["task_list_id"])
                if not local_list:
                    raise AppError("Task list no longer exists locally", 404)
                google_list_id = local_list.get("google_id") or local_list["id"]
                if op["action"] == "create":
                    if task["deleted"] or task["google_id"]:
                        self.db.delete_op(op["id"])
                        continue
                    marker = f"<!-- poke-tasks:{task['id']} -->"
                    remote = self.google.find_task_by_marker(google_list_id, marker)
                    if not remote:
                        remote = self.google.create_task(google_list_id, task)
                    self.db.set_google_id(task["id"], remote["id"], remote.get("updated"))
                    self.db.mark_synced(task["id"], remote.get("updated"))
                    self.db.delete_op(op["id"])
                    pushed += 1
                elif op["action"] == "update":
                    if task["deleted"] or not task["google_id"]:
                        if task["deleted"]:
                            self.db.delete_op(op["id"])
                        continue
                    remote = self.google.update_task(google_list_id, task)
                    self.db.mark_synced(task["id"], remote.get("updated"))
                    self.db.delete_op(op["id"])
                    pushed += 1
                elif op["action"] == "delete":
                    if task["google_id"]:
                        try:
                            self.google.delete_task(google_list_id, task["google_id"])
                        except GoogleError as exc:
                            if exc.status != 404:
                                raise
                    self.db.delete_op(op["id"])
                    pushed += 1
                else:
                    self.db.delete_op(op["id"])
            except Exception as exc:  # keep later operations available
                attempts = int(op["attempts"]) + 1
                message = safe_error(exc)
                self.db.fail_op(op["id"], attempts, message)
                errors.append({"task_id": task["id"], "action": op["action"], "error": message, "attempts": attempts})
        return {"pushed": pushed, "pending": self.db.pending_count(), "errors": errors}

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "list_task_lists":
            try:
                self._process_pending()
                self._sync_remote()
                return {"task_lists": self.db.list_task_lists(), "offline": False, "pending": self.db.pending_count()}
            except Exception as exc:
                return {"task_lists": self.db.list_task_lists(), "offline": True, "pending": self.db.pending_count(), "error": safe_error(exc, "Google unavailable; returned local cache")}
        if name == "list_tasks":
            list_id = args.get("task_list_id")
            if not list_id:
                raise AppError("task_list_id is required")
            try:
                self._process_pending()
                self._sync_remote(list_id)
                offline = False
                error = None
            except Exception as exc:
                offline = True
                error = safe_error(exc, "Google unavailable; returned local cache")
            result = {"tasks": self.db.list_tasks(list_id, bool(args.get("include_completed", False))), "offline": offline, "pending": self.db.pending_count()}
            if error:
                result["error"] = error
            return result
        if name == "create_task":
            list_id = args.get("task_list_id")
            title = str(args.get("title", "")).strip()
            if not list_id or not title:
                raise AppError("task_list_id and title are required")
            if not self.db.get_task_list(list_id):
                raise AppError("Task list not found in local cache; authorize Google and sync first", 404)
            task = self.db.create_local_task(list_id, {**args, "title": title})
            self.db.queue_op(task, "create")
            sync = self._process_pending()
            return {"task": self.db.get_task(task["id"]), "queued": bool(sync["pending"]), "sync": sync}
        if name == "update_task":
            task_id = args.get("task_id")
            if not task_id:
                raise AppError("task_id is required")
            task = self.db.update_task(task_id, args)
            self.db.queue_op(task, "update")
            sync = self._process_pending()
            return {"task": self.db.get_task(task_id), "queued": bool(sync["pending"]), "sync": sync}
        if name == "complete_task" or name == "reopen_task":
            task_id = args.get("task_id")
            task = self.db.update_task(task_id, {"status": "completed" if name == "complete_task" else "needsAction"})
            self.db.queue_op(task, "update")
            sync = self._process_pending()
            return {"task": self.db.get_task(task_id), "queued": bool(sync["pending"]), "sync": sync}
        if name == "delete_task":
            task_id = args.get("task_id")
            task = self.db.mark_deleted(task_id)
            self.db.queue_op(task, "delete")
            sync = self._process_pending()
            return {"task": self.db.get_task(task_id), "queued": bool(sync["pending"]), "sync": sync}
        if name == "sync_tasks":
            list_id = args.get("task_list_id")
            pushed = self._process_pending()
            try:
                pulled = self._sync_remote(list_id)
                return {"offline": False, **pushed, **pulled, "pending": self.db.pending_count()}
            except Exception as exc:
                return {"offline": True, **pushed, "pending": self.db.pending_count(), "error": safe_error(exc, "Google unavailable; local changes remain queued")}
        raise AppError(f"Unknown tool: {name}", -32601)

    def rpc(self, request: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        request_id = request.get("id")
        if request.get("jsonrpc") != "2.0":
            return 200, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32600, "message": "Invalid JSON-RPC request"}}
        method = request.get("method")
        params = request.get("params") or {}
        if method == "notifications/initialized" or method == "notifications/cancelled":
            return 202, None
        if method == "ping":
            return 200, {"jsonrpc": "2.0", "id": request_id, "result": {}}
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
            return 200, {"jsonrpc": "2.0", "id": request_id, "result": {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}}, "serverInfo": {"name": "poke-google-tasks", "version": "1.0.0"}}}
        if method == "tools/list":
            return 200, {"jsonrpc": "2.0", "id": request_id, "result": {"tools": self.tool_definitions()}}
        if method == "tools/call":
            try:
                result = self.call_tool(str(params.get("name", "")), params.get("arguments") or {})
                return 200, {"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}], "structuredContent": result}}
            except AppError as exc:
                return 200, {"jsonrpc": "2.0", "id": request_id, "result": {"isError": True, "content": [{"type": "text", "text": safe_error(exc)}]}}
            except Exception as exc:
                LOG.exception("MCP tool failed")
                return 200, {"jsonrpc": "2.0", "id": request_id, "result": {"isError": True, "content": [{"type": "text", "text": "Internal server error"}]}}
        return 200, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}

    def handle(self, method: str, path: str, headers: dict[str, str], body: bytes = b"") -> tuple[int, dict[str, str], bytes]:
        parsed = urllib.parse.urlsplit(path)
        route = parsed.path
        if route == "/healthz":
            return 200, {"Content-Type": "application/json"}, json_bytes({"status": "ok", "service": "poke-google-tasks"})
        if route == "/google/oauth":
            if method != "GET":
                return 405, {"Content-Type": "application/json"}, json_bytes({"error": "method_not_allowed"})
            if not self.config.client_id or not self.config.client_secret or not self.config.redirect_uri:
                return 503, {"Content-Type": "application/json"}, json_bytes({"error": "oauth_not_configured", "message": "Set GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, and GOOGLE_REDIRECT_URI"})
            state = secrets.token_urlsafe(32)
            self.db.save_oauth_state(state, time.time() + 600)
            query = urllib.parse.urlencode({"client_id": self.config.client_id, "redirect_uri": self.config.redirect_uri, "response_type": "code", "scope": TASKS_SCOPE, "access_type": "offline", "include_granted_scopes": "true", "prompt": "consent", "state": state})
            return 302, {"Location": f"{GOOGLE_AUTH_URL}?{query}", "Content-Type": "application/json"}, b""
        if route == "/callback":
            if method != "GET":
                return 405, {"Content-Type": "application/json"}, json_bytes({"error": "method_not_allowed"})
            query = urllib.parse.parse_qs(parsed.query)
            if query.get("error"):
                return 400, {"Content-Type": "application/json"}, json_bytes({"error": "google_authorization_denied", "message": "Google authorization was denied"})
            state = query.get("state", [""])[0]
            code = query.get("code", [""])[0]
            if not state or not self.db.consume_oauth_state(state):
                return 400, {"Content-Type": "application/json"}, json_bytes({"error": "invalid_oauth_state", "message": "OAuth state is missing, expired, or already used"})
            if not code:
                return 400, {"Content-Type": "application/json"}, json_bytes({"error": "missing_authorization_code"})
            try:
                result = self.google.exchange_code(code)
                return 200, {"Content-Type": "application/json"}, json_bytes({"ok": True, "message": "Google Tasks authorization completed", **result})
            except AppError as exc:
                return exc.status, {"Content-Type": "application/json"}, json_bytes({"error": "oauth_exchange_failed", "message": safe_error(exc)})
        if route == "/mcp":
            if method != "POST":
                return 405, {"Content-Type": "application/json", "Allow": "POST"}, json_bytes({"error": "method_not_allowed", "message": "MCP uses POST /mcp"})
            if not self._auth_ok(headers):
                return 401, {"Content-Type": "application/json", "WWW-Authenticate": "Bearer"}, json_bytes({"error": "unauthorized", "message": "Send Authorization: Bearer <MCP_BEARER_TOKEN>"})
            try:
                request = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return 400, {"Content-Type": "application/json"}, json_bytes({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            if not isinstance(request, dict):
                return 400, {"Content-Type": "application/json"}, json_bytes({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid JSON-RPC request"}})
            status, response = self.rpc(request)
            return status, {"Content-Type": "application/json"}, json_bytes(response) if response is not None else b""
        return 404, {"Content-Type": "application/json"}, json_bytes({"error": "not_found", "message": "Route not found"})


class RequestHandler(http.server.BaseHTTPRequestHandler):
    server_version = "poke-google-tasks/1.0"

    def _dispatch(self, include_body: bool = True) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b""
        try:
            status, headers, response = self.server.application.handle(self.command, self.path, dict(self.headers), body)  # type: ignore[attr-defined]
        except Exception:
            LOG.exception("Unhandled request failure")
            status, headers, response = 500, {"Content-Type": "application/json"}, json_bytes({"error": "internal_server_error", "message": "Internal server error"})
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        if response:
            self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        if response and include_body:
            self.wfile.write(response)

    def do_GET(self) -> None:
        self._dispatch()

    def do_POST(self) -> None:
        self._dispatch()

    def do_HEAD(self) -> None:
        self._dispatch(include_body=False)

    def log_message(self, format: str, *args: Any) -> None:
        # Never log query strings: OAuth codes and state values are query parameters.
        LOG.info("%s %s", self.command, self.path.split("?", 1)[0])


class ApplicationServer(http.server.ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], application: MCPServer):
        super().__init__(address, RequestHandler)
        self.application = application


def validate_startup(config: Config) -> None:
    missing: list[str] = []
    if not config.mcp_token:
        missing.append("MCP_BEARER_TOKEN (or MCP_AUTH_TOKEN)")
    for name, value in (("GOOGLE_CLIENT_ID", config.client_id), ("GOOGLE_CLIENT_SECRET", config.client_secret), ("GOOGLE_REDIRECT_URI", config.redirect_uri)):
        if not value:
            missing.append(name)
    if missing:
        LOG.warning("Missing configuration variable(s): %s", ", ".join(missing))
    if not config.refresh_token:
        LOG.info("GOOGLE_REFRESH_TOKEN is not set; use /google/oauth to authorize and persist a refresh token")


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    config = Config.from_env()
    validate_startup(config)
    application = MCPServer(config)
    application.start_background_worker()
    server = ApplicationServer(("0.0.0.0", config.port), application)
    LOG.info("Listening on 0.0.0.0:%s", config.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        application.stop_background_worker()
        application.db.close()


if __name__ == "__main__":
    main()
