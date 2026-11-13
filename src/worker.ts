type D1Row = Record<string, unknown>;
type D1Result<T extends D1Row = D1Row> = { results: T[]; success: boolean; meta?: { changes?: number; last_row_id?: number } };
type D1Prepared = {
  bind(...values: unknown[]): D1Prepared;
  first<T extends D1Row = D1Row>(): Promise<T | null>;
  all<T extends D1Row = D1Row>(): Promise<D1Result<T>>;
  run(): Promise<D1Result>;
};
type D1Database = { prepare(query: string): D1Prepared };

type Env = {
  DB: D1Database;
  MCP_BEARER_TOKEN?: string;
  MCP_AUTH_TOKEN?: string;
  GOOGLE_CLIENT_ID?: string;
  GOOGLE_CLIENT_SECRET?: string;
  GOOGLE_REDIRECT_URI?: string;
  GOOGLE_OAUTH_REDIRECT_URI?: string;
  GOOGLE_REFRESH_TOKEN?: string;
};

type ExecutionContext = { waitUntil(promise: Promise<unknown>): void };

type TaskList = {
  id: string;
  google_id: string | null;
  title: string;
  updated_at: string | null;
  deleted: boolean;
};

type Task = {
  id: string;
  google_id: string | null;
  task_list_id: string;
  title: string;
  notes: string;
  due: string | null;
  status: string;
  parent: string | null;
  position: string | null;
  updated_at: string;
  google_updated_at: string | null;
  deleted: boolean;
  local_dirty: boolean;
};

type PendingOp = {
  id: number;
  entity_id: string;
  action: "create" | "update" | "delete";
  attempts: number;
};

const GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth";
const GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token";
const GOOGLE_TASKS_URL = "https://tasks.googleapis.com/tasks/v1";
const TASKS_SCOPE = "https://www.googleapis.com/auth/tasks";
const SUPPORTED_PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"];
let accessToken: string | undefined;
let accessExpiresAt = 0;

class AppError extends Error {
  constructor(public readonly status = 400, message = "Request failed") { super(message); }
}

function now(): string { return new Date().toISOString(); }
function json(data: unknown, status = 200, headers: HeadersInit = {}): Response {
  return new Response(JSON.stringify(data), { status, headers: { "content-type": "application/json; charset=utf-8", ...headers } });
}
function safeError(error: unknown, fallback = "Google API request failed", env?: Env): string {
  let message = error instanceof Error ? error.message : String(error || fallback);
  for (const secret of [env?.GOOGLE_CLIENT_SECRET, env?.GOOGLE_REFRESH_TOKEN, env?.MCP_BEARER_TOKEN, env?.MCP_AUTH_TOKEN]) {
    if (secret) message = message.replaceAll(secret, "[redacted]");
  }
  return message.slice(0, 500);
}
function cors(response: Response): Response {
  const headers = new Headers(response.headers);
  headers.set("access-control-allow-origin", "*");
  headers.set("access-control-allow-methods", "GET,POST,OPTIONS");
  headers.set("access-control-allow-headers", "Content-Type, Authorization, Accept, MCP-Protocol-Version");
  return new Response(response.body, { status: response.status, headers });
}
function asBoolean(value: unknown): boolean { return Number(value) === 1; }
function taskFromRow(row: D1Row): Task {
  return {
    id: String(row.id), google_id: row.google_id == null ? null : String(row.google_id), task_list_id: String(row.task_list_id),
    title: String(row.title), notes: row.notes == null ? "" : String(row.notes), due: row.due == null ? null : String(row.due),
    status: String(row.status), parent: row.parent == null ? null : String(row.parent), position: row.position == null ? null : String(row.position),
    updated_at: String(row.updated_at), google_updated_at: row.google_updated_at == null ? null : String(row.google_updated_at),
    deleted: asBoolean(row.deleted), local_dirty: asBoolean(row.local_dirty),
  };
}

class Database {
  constructor(private readonly db: D1Database) {}
  async setting(key: string): Promise<string | null> {
    const row = await this.db.prepare("SELECT value FROM settings WHERE key=?").bind(key).first();
    return row?.value == null ? null : String(row.value);
  }
  async setSetting(key: string, value: string): Promise<void> {
    await this.db.prepare("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value").bind(key, value).run();
  }
  async saveOAuthState(state: string, expiresAt: number): Promise<void> {
    await this.db.prepare("DELETE FROM oauth_state WHERE expires_at < ?").bind(Date.now() / 1000).run();
    await this.db.prepare("INSERT INTO oauth_state(state,expires_at) VALUES(?,?)").bind(state, expiresAt).run();
  }
  async consumeOAuthState(state: string): Promise<boolean> {
    const row = await this.db.prepare("SELECT expires_at FROM oauth_state WHERE state=?").bind(state).first();
    await this.db.prepare("DELETE FROM oauth_state WHERE state=?").bind(state).run();
    return Boolean(row && Number(row.expires_at) >= Date.now() / 1000);
  }
  async listTaskLists(): Promise<TaskList[]> {
    const { results } = await this.db.prepare("SELECT * FROM task_lists WHERE deleted=0 ORDER BY title COLLATE NOCASE").all();
    return results.map((row) => ({ id: String(row.id), google_id: row.google_id == null ? null : String(row.google_id), title: String(row.title), updated_at: row.updated_at == null ? null : String(row.updated_at), deleted: asBoolean(row.deleted) }));
  }
  async getTaskList(id: string): Promise<TaskList | null> {
    const row = await this.db.prepare("SELECT * FROM task_lists WHERE id=? AND deleted=0").bind(id).first();
    return row ? { id: String(row.id), google_id: row.google_id == null ? null : String(row.google_id), title: String(row.title), updated_at: row.updated_at == null ? null : String(row.updated_at), deleted: asBoolean(row.deleted) } : null;
  }
  async upsertTaskList(remote: Record<string, unknown>): Promise<void> {
    await this.db.prepare("INSERT INTO task_lists(id,google_id,title,updated_at,deleted) VALUES(?,?,?,?,0) ON CONFLICT(id) DO UPDATE SET google_id=excluded.google_id,title=excluded.title,updated_at=excluded.updated_at,deleted=0")
      .bind(String(remote.id), String(remote.id), String(remote.title ?? ""), remote.updated ?? null).run();
  }
  async createTask(listId: string, fields: Record<string, unknown>): Promise<Task> {
    const id = `local_${crypto.randomUUID().replaceAll("-", "")}`;
    await this.db.prepare("INSERT INTO tasks(id,task_list_id,title,notes,due,status,parent,position,updated_at,deleted,local_dirty) VALUES(?,?,?,?,?,?,?,?,?,0,1)")
      .bind(id, listId, String(fields.title), String(fields.notes ?? ""), fields.due ?? null, String(fields.status ?? "needsAction"), fields.parent ?? null, fields.position ?? null, now()).run();
    return (await this.getTask(id))!;
  }
  async getTask(id: string): Promise<Task | null> {
    const row = await this.db.prepare("SELECT * FROM tasks WHERE id=?").bind(id).first();
    return row ? taskFromRow(row) : null;
  }
  async listTasks(listId: string, includeCompleted: boolean): Promise<Task[]> {
    let sql = "SELECT * FROM tasks WHERE task_list_id=? AND deleted=0";
    if (!includeCompleted) sql += " AND status != 'completed'";
    sql += " ORDER BY CASE WHEN status='completed' THEN 1 ELSE 0 END, position, updated_at";
    const { results } = await this.db.prepare(sql).bind(listId).all();
    return results.map(taskFromRow);
  }
  async updateTask(id: string, fields: Record<string, unknown>): Promise<Task> {
    const allowed = ["title", "notes", "due", "status", "parent", "position"];
    const changes = Object.entries(fields).filter(([key]) => allowed.includes(key));
    if (!await this.getTask(id)) throw new AppError(404, "Task not found");
    if (changes.length) {
      const assignments = [...changes.map(([key]) => `${key}=?`), "updated_at=?", "local_dirty=1"].join(",");
      await this.db.prepare(`UPDATE tasks SET ${assignments} WHERE id=?`).bind(...changes.map(([, value]) => value), now(), id).run();
    }
    return (await this.getTask(id))!;
  }
  async markDeleted(id: string): Promise<Task> {
    if (!await this.getTask(id)) throw new AppError(404, "Task not found");
    await this.db.prepare("UPDATE tasks SET deleted=1,local_dirty=1,updated_at=? WHERE id=?").bind(now(), id).run();
    return (await this.getTask(id))!;
  }
  async setGoogleId(id: string, googleId: string, updated: string | null): Promise<void> {
    await this.db.prepare("UPDATE tasks SET google_id=?,google_updated_at=? WHERE id=?").bind(googleId, updated, id).run();
  }
  async markSynced(id: string, updated: string | null): Promise<void> {
    await this.db.prepare("UPDATE tasks SET local_dirty=0,google_updated_at=COALESCE(?,google_updated_at) WHERE id=?").bind(updated, id).run();
  }
  async upsertRemoteTask(listId: string, remote: Record<string, unknown>): Promise<Task> {
    const googleId = String(remote.id ?? "");
    if (!googleId) throw new AppError(502, "Google returned a task without an id");
    const existing = await this.db.prepare("SELECT * FROM tasks WHERE google_id=?").bind(googleId).first();
    if (existing && asBoolean(existing.local_dirty)) return taskFromRow(existing);
    const id = existing ? String(existing.id) : `local_${crypto.randomUUID().replaceAll("-", "")}`;
    await this.db.prepare("INSERT INTO tasks(id,google_id,task_list_id,title,notes,due,status,parent,position,updated_at,google_updated_at,deleted,local_dirty) VALUES(?,?,?,?,?,?,?,?,?,?,?,0,0) ON CONFLICT(google_id) DO UPDATE SET task_list_id=excluded.task_list_id,title=excluded.title,notes=excluded.notes,due=excluded.due,status=excluded.status,parent=excluded.parent,position=excluded.position,updated_at=excluded.updated_at,google_updated_at=excluded.google_updated_at,deleted=0,local_dirty=0")
      .bind(id, googleId, listId, String(remote.title ?? ""), String(remote.notes ?? ""), remote.due ?? null, String(remote.status ?? "needsAction"), remote.parent ?? null, remote.position ?? null, String(remote.updated ?? now()), remote.updated ?? null).run();
    return (await this.getTask(id))!;
  }
  async queueOp(task: Task, action: PendingOp["action"]): Promise<void> {
    await this.db.prepare("INSERT INTO pending_ops(op_key,entity_type,entity_id,action,payload,created_at,next_attempt_at) VALUES(?,?,?,?,?,?,0) ON CONFLICT(op_key) DO UPDATE SET payload=excluded.payload,next_attempt_at=0,last_error=NULL")
      .bind(`${action}:task:${task.id}`, "task", task.id, action, JSON.stringify(task), now()).run();
  }
  async pendingOps(): Promise<PendingOp[]> {
    const { results } = await this.db.prepare("SELECT id,entity_id,action,attempts FROM pending_ops WHERE next_attempt_at <= ? ORDER BY id").bind(Date.now() / 1000).all();
    return results.map((row) => ({ id: Number(row.id), entity_id: String(row.entity_id), action: String(row.action) as PendingOp["action"], attempts: Number(row.attempts) }));
  }
  async deleteOp(id: number): Promise<void> { await this.db.prepare("DELETE FROM pending_ops WHERE id=?").bind(id).run(); }
  async failOp(id: number, attempts: number, error: string): Promise<void> { await this.db.prepare("UPDATE pending_ops SET attempts=?,next_attempt_at=?,last_error=? WHERE id=?").bind(attempts, Date.now() / 1000 + Math.min(300, 2 ** Math.min(attempts, 8)), error, id).run(); }
  async pendingCount(): Promise<number> { const row = await this.db.prepare("SELECT COUNT(*) AS n FROM pending_ops").first(); return Number(row?.n ?? 0); }
}

class GoogleTasks {
  constructor(private readonly env: Env, private readonly db: Database) {}
  private async refresh(): Promise<string> {
    const refreshToken = await this.db.setting("google_refresh_token") ?? this.env.GOOGLE_REFRESH_TOKEN;
    if (!refreshToken || !this.env.GOOGLE_CLIENT_ID || !this.env.GOOGLE_CLIENT_SECRET) throw new AppError(503, "Google OAuth is not configured; visit /google/oauth");
    const body = new URLSearchParams({ client_id: this.env.GOOGLE_CLIENT_ID, client_secret: this.env.GOOGLE_CLIENT_SECRET, refresh_token: refreshToken, grant_type: "refresh_token" });
    const response = await fetch(GOOGLE_TOKEN_URL, { method: "POST", headers: { "content-type": "application/x-www-form-urlencoded" }, body });
    if (!response.ok) throw new AppError(response.status === 400 || response.status === 401 ? 401 : 503, response.status === 400 || response.status === 401 ? "Google refresh token or OAuth client credentials are invalid; visit /google/oauth" : `Google token refresh failed (HTTP ${response.status})`);
    const data = await response.json() as { access_token?: string; expires_in?: number };
    if (!data.access_token) throw new AppError(502, "Google token refresh returned no access token");
    accessToken = data.access_token;
    accessExpiresAt = Date.now() + Math.max(60, (data.expires_in ?? 3600) - 60) * 1000;
    return accessToken;
  }
  private async token(): Promise<string> { return accessToken && Date.now() < accessExpiresAt ? accessToken : this.refresh(); }
  async exchangeCode(code: string): Promise<Record<string, unknown>> {
    const redirectUri = this.env.GOOGLE_REDIRECT_URI ?? this.env.GOOGLE_OAUTH_REDIRECT_URI;
    if (!this.env.GOOGLE_CLIENT_ID || !this.env.GOOGLE_CLIENT_SECRET || !redirectUri) throw new AppError(503, "Google OAuth is not configured; missing client ID, client secret, or redirect URI");
    const body = new URLSearchParams({ code, client_id: this.env.GOOGLE_CLIENT_ID, client_secret: this.env.GOOGLE_CLIENT_SECRET, redirect_uri: redirectUri, grant_type: "authorization_code" });
    const response = await fetch(GOOGLE_TOKEN_URL, { method: "POST", headers: { "content-type": "application/x-www-form-urlencoded" }, body });
    if (!response.ok) throw new AppError(response.status === 400 || response.status === 401 ? 400 : 503, response.status === 400 || response.status === 401 ? "Google rejected the authorization code or redirect URI" : `Google OAuth exchange failed (HTTP ${response.status})`);
    const data = await response.json() as { refresh_token?: string; access_token?: string; expires_in?: number; scope?: string };
    if (data.refresh_token) await this.db.setSetting("google_refresh_token", data.refresh_token);
    if (data.access_token) { accessToken = data.access_token; accessExpiresAt = Date.now() + Math.max(60, (data.expires_in ?? 3600) - 60) * 1000; }
    return { scope: data.scope ?? TASKS_SCOPE, has_refresh_token: Boolean(data.refresh_token) };
  }
  private async request(method: string, path: string, body?: Record<string, unknown>, query?: Record<string, string | number | undefined>, retry = true): Promise<Record<string, unknown>> {
    const token = await this.token();
    const url = new URL(GOOGLE_TASKS_URL + path);
    for (const [key, value] of Object.entries(query ?? {})) if (value !== undefined) url.searchParams.set(key, String(value));
    const response = await fetch(url, { method, headers: { Authorization: `Bearer ${token}`, Accept: "application/json", ...(body ? { "content-type": "application/json" } : {}) }, body: body ? JSON.stringify(body) : undefined });
    if (response.status === 401 && retry) { accessToken = undefined; return this.request(method, path, body, query, false); }
    if ([408, 429, 500, 502, 503, 504].includes(response.status)) throw new AppError(503, `Google Tasks temporarily unavailable (HTTP ${response.status})`);
    if (response.status === 404) throw new AppError(404, "Google task was not found");
    if (!response.ok) throw new AppError(502, `Google Tasks request failed (HTTP ${response.status})`);
    return await response.json() as Record<string, unknown>;
  }
  async lists(): Promise<Record<string, unknown>[]> {
    const result: Record<string, unknown>[] = []; let page: string | undefined;
    do { const data = await this.request("GET", "/users/@me/lists", undefined, { maxResults: 100, pageToken: page }); result.push(...((data.items as Record<string, unknown>[] | undefined) ?? [])); page = data.nextPageToken as string | undefined; } while (page);
    return result;
  }
  async tasks(listId: string): Promise<Record<string, unknown>[]> {
    const result: Record<string, unknown>[] = []; let page: string | undefined;
    do { const data = await this.request("GET", `/lists/${encodeURIComponent(listId)}/tasks`, undefined, { maxResults: 100, showCompleted: "true", showHidden: "true", pageToken: page }); result.push(...((data.items as Record<string, unknown>[] | undefined) ?? [])); page = data.nextPageToken as string | undefined; } while (page);
    return result;
  }
  async findTask(listId: string, marker: string): Promise<Record<string, unknown> | null> { return (await this.tasks(listId)).find((task) => String(task.notes ?? "").includes(marker)) ?? null; }
  async createTask(listId: string, task: Task): Promise<Record<string, unknown>> {
    const marker = `<!-- poke-tasks:${task.id} -->`; const notes = String(task.notes ?? "").includes(marker) ? task.notes : `${task.notes ?? ""}\n${marker}`.trim();
    return this.request("POST", `/lists/${encodeURIComponent(listId)}/tasks`, { title: task.title, notes, ...(task.due ? { due: task.due } : {}), ...(task.status ? { status: task.status } : {}), ...(task.parent ? { parent: task.parent } : {}), ...(task.position ? { position: task.position } : {}) });
  }
  async updateTask(listId: string, task: Task): Promise<Record<string, unknown>> { return this.request("PATCH", `/lists/${encodeURIComponent(listId)}/tasks/${encodeURIComponent(task.google_id!)}`, { title: task.title, notes: task.notes, status: task.status, ...(task.due ? { due: task.due } : {}), ...(task.parent ? { parent: task.parent } : {}), ...(task.position ? { position: task.position } : {}) }); }
  async deleteTask(listId: string, taskId: string): Promise<void> { await this.request("DELETE", `/lists/${encodeURIComponent(listId)}/tasks/${encodeURIComponent(taskId)}`); }
}

class TasksApp {
  private readonly db: Database;
  private readonly google: GoogleTasks;
  constructor(private readonly env: Env) { this.db = new Database(env.DB); this.google = new GoogleTasks(env, this.db); }
  private authOk(request: Request): boolean { const expected = this.env.MCP_BEARER_TOKEN ?? this.env.MCP_AUTH_TOKEN; return Boolean(expected && request.headers.get("authorization") === `Bearer ${expected}`); }
  private async syncRemote(listId?: string): Promise<{ pulled: number; lists: number }> {
    const lists = await this.google.lists(); for (const list of lists) await this.db.upsertTaskList(list);
    const selected = listId ? [listId] : (await this.db.listTaskLists()).map((list) => list.id); let pulled = 0;
    for (const localId of selected) { const local = await this.db.getTaskList(localId); if (!local) continue; for (const task of await this.google.tasks(local.google_id ?? local.id)) { await this.db.upsertRemoteTask(localId, task); pulled++; } }
    return { pulled, lists: lists.length };
  }
  private async processPending(): Promise<{ pushed: number; pending: number; errors: Record<string, unknown>[] }> {
    let pushed = 0; const errors: Record<string, unknown>[] = [];
    for (const op of await this.db.pendingOps()) {
      const task = await this.db.getTask(op.entity_id); if (!task) { await this.db.deleteOp(op.id); continue; }
      try {
        const localList = await this.db.getTaskList(task.task_list_id); if (!localList) throw new AppError(404, "Task list no longer exists locally");
        const googleListId = localList.google_id ?? localList.id;
        if (op.action === "create") {
          if (task.deleted || task.google_id) { await this.db.deleteOp(op.id); continue; }
          const marker = `<!-- poke-tasks:${task.id} -->`; const remote = await this.google.findTask(googleListId, marker) ?? await this.google.createTask(googleListId, task);
          await this.db.setGoogleId(task.id, String(remote.id), remote.updated == null ? null : String(remote.updated)); await this.db.markSynced(task.id, remote.updated == null ? null : String(remote.updated)); await this.db.deleteOp(op.id); pushed++;
        } else if (op.action === "update") {
          if (task.deleted || !task.google_id) { if (task.deleted) await this.db.deleteOp(op.id); continue; }
          const remote = await this.google.updateTask(googleListId, task); await this.db.markSynced(task.id, remote.updated == null ? null : String(remote.updated)); await this.db.deleteOp(op.id); pushed++;
        } else {
          if (task.google_id) { try { await this.google.deleteTask(googleListId, task.google_id); } catch (error) { if (!(error instanceof AppError) || error.status !== 404) throw error; } }
          await this.db.deleteOp(op.id); pushed++;
        }
      } catch (error) { const attempts = op.attempts + 1; await this.db.failOp(op.id, attempts, safeError(error, "Google sync failed", this.env)); errors.push({ task_id: task.id, action: op.action, error: safeError(error, "Google sync failed", this.env), attempts }); }
    }
    return { pushed, pending: await this.db.pendingCount(), errors };
  }
  private definitions(): Record<string, unknown>[] {
    return [
      { name: "list_task_lists", description: "List Google Tasks task lists, using the local cache if Google is unavailable.", inputSchema: { type: "object", properties: {} } },
      { name: "list_tasks", description: "List active tasks by default; set include_completed to include completed tasks.", inputSchema: { type: "object", properties: { task_list_id: { type: "string" }, include_completed: { type: "boolean" } }, required: ["task_list_id"] } },
      { name: "create_task", description: "Create a task locally and synchronize it with Google Tasks when available.", inputSchema: { type: "object", properties: { task_list_id: { type: "string" }, title: { type: "string" }, notes: { type: "string" }, due: { type: "string" } }, required: ["task_list_id", "title"] } },
      { name: "update_task", description: "Update a task; changes are retained locally and queued if Google is unavailable.", inputSchema: { type: "object", properties: { task_id: { type: "string" }, title: { type: "string" }, notes: { type: "string" }, due: { type: "string" }, status: { type: "string" } }, required: ["task_id"] } },
      { name: "complete_task", description: "Mark a task completed. Completed tasks are hidden from active lists.", inputSchema: { type: "object", properties: { task_id: { type: "string" } }, required: ["task_id"] } },
      { name: "reopen_task", description: "Reopen a completed task.", inputSchema: { type: "object", properties: { task_id: { type: "string" } }, required: ["task_id"] } },
      { name: "delete_task", description: "Delete a task locally and queue deletion in Google Tasks.", inputSchema: { type: "object", properties: { task_id: { type: "string" } }, required: ["task_id"] } },
      { name: "sync_tasks", description: "Push queued local changes and pull Google Tasks changes.", inputSchema: { type: "object", properties: { task_list_id: { type: "string" } } } },
    ];
  }
  async callTool(name: string, args: Record<string, unknown>): Promise<Record<string, unknown>> {
    if (name === "list_task_lists") { try { const pushed = await this.processPending(); const pulled = await this.syncRemote(); return { task_lists: await this.db.listTaskLists(), offline: false, ...pushed, ...pulled }; } catch (error) { return { task_lists: await this.db.listTaskLists(), offline: true, pending: await this.db.pendingCount(), error: safeError(error, "Google unavailable; returned local cache", this.env) }; } }
    if (name === "list_tasks") { const listId = String(args.task_list_id ?? ""); if (!listId) throw new AppError(400, "task_list_id is required"); let offline = false; let error: string | undefined; try { await this.processPending(); await this.syncRemote(listId); } catch (caught) { offline = true; error = safeError(caught, "Google unavailable; returned local cache", this.env); } return { tasks: await this.db.listTasks(listId, Boolean(args.include_completed)), offline, pending: await this.db.pendingCount(), ...(error ? { error } : {}) }; }
    if (name === "create_task") { const listId = String(args.task_list_id ?? ""); const title = String(args.title ?? "").trim(); if (!listId || !title) throw new AppError(400, "task_list_id and title are required"); if (!await this.db.getTaskList(listId)) throw new AppError(404, "Task list not found in local cache; authorize Google and sync first"); const task = await this.db.createTask(listId, { ...args, title }); await this.db.queueOp(task, "create"); const sync = await this.processPending(); return { task: await this.db.getTask(task.id), queued: Boolean(sync.pending), sync }; }
    if (name === "update_task") { const id = String(args.task_id ?? ""); if (!id) throw new AppError(400, "task_id is required"); const task = await this.db.updateTask(id, args); await this.db.queueOp(task, "update"); const sync = await this.processPending(); return { task: await this.db.getTask(id), queued: Boolean(sync.pending), sync }; }
    if (name === "complete_task" || name === "reopen_task") { const id = String(args.task_id ?? ""); const task = await this.db.updateTask(id, { status: name === "complete_task" ? "completed" : "needsAction" }); await this.db.queueOp(task, "update"); const sync = await this.processPending(); return { task: await this.db.getTask(id), queued: Boolean(sync.pending), sync }; }
    if (name === "delete_task") { const id = String(args.task_id ?? ""); const task = await this.db.markDeleted(id); await this.db.queueOp(task, "delete"); const sync = await this.processPending(); return { task: await this.db.getTask(id), queued: Boolean(sync.pending), sync }; }
    if (name === "sync_tasks") { const pushed = await this.processPending(); try { return { offline: false, ...pushed, ...(await this.syncRemote(args.task_list_id ? String(args.task_list_id) : undefined)), pending: await this.db.pendingCount() }; } catch (error) { return { offline: true, ...pushed, pending: await this.db.pendingCount(), error: safeError(error, "Google unavailable; local changes remain queued", this.env) }; } }
    throw new AppError(400, `Unknown tool: ${name}`);
  }
  async rpc(request: Record<string, unknown>): Promise<Record<string, unknown> | null> {
    const id = request.id ?? null; if (request.jsonrpc !== "2.0") return { jsonrpc: "2.0", id, error: { code: -32600, message: "Invalid JSON-RPC request" } };
    const method = String(request.method ?? ""); const params = (request.params ?? {}) as Record<string, unknown>;
    if (["notifications/initialized", "notifications/cancelled"].includes(method)) return null;
    if (method === "ping") return { jsonrpc: "2.0", id, result: {} };
    if (method === "initialize") { const requested = String(params.protocolVersion ?? ""); const version = SUPPORTED_PROTOCOL_VERSIONS.includes(requested) ? requested : SUPPORTED_PROTOCOL_VERSIONS[0]; return { jsonrpc: "2.0", id, result: { protocolVersion: version, capabilities: { tools: { listChanged: false } }, serverInfo: { name: "poke-google-tasks", version: "1.0.0" } } }; }
    if (method === "tools/list") return { jsonrpc: "2.0", id, result: { tools: this.definitions() } };
    if (method === "tools/call") { try { const result = await this.callTool(String(params.name ?? ""), (params.arguments ?? {}) as Record<string, unknown>); return { jsonrpc: "2.0", id, result: { content: [{ type: "text", text: JSON.stringify(result) }], structuredContent: result } }; } catch (error) { const message = safeError(error, "Internal server error", this.env); return { jsonrpc: "2.0", id, result: { isError: true, content: [{ type: "text", text: message }] } }; } }
    return { jsonrpc: "2.0", id, error: { code: -32601, message: `Method not found: ${method}` } };
  }
  async request(request: Request): Promise<Response> {
    if (!this.authOk(request)) return json({ error: "unauthorized", message: "Send Authorization: Bearer <MCP_BEARER_TOKEN>" }, 401, { "www-authenticate": "Bearer" });
    let payload: Record<string, unknown>; try { payload = await request.json() as Record<string, unknown>; } catch { return json({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "Parse error" } }, 400); }
    const result = await this.rpc(payload); return result ? json(result) : new Response(null, { status: 202 });
  }
  async oauthStart(): Promise<Response> {
    const clientId = this.env.GOOGLE_CLIENT_ID; const redirectUri = this.env.GOOGLE_REDIRECT_URI ?? this.env.GOOGLE_OAUTH_REDIRECT_URI;
    if (!clientId || !this.env.GOOGLE_CLIENT_SECRET || !redirectUri) return json({ error: "oauth_not_configured", message: "Set GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, and GOOGLE_REDIRECT_URI" }, 503);
    const state = crypto.randomUUID(); await this.db.saveOAuthState(state, Date.now() / 1000 + 600);
    const query = new URLSearchParams({ client_id: clientId, redirect_uri: redirectUri, response_type: "code", scope: TASKS_SCOPE, access_type: "offline", include_granted_scopes: "true", prompt: "consent", state });
    return Response.redirect(`${GOOGLE_AUTH_URL}?${query}`, 302);
  }
  async oauthCallback(url: URL): Promise<Response> {
    const error = url.searchParams.get("error"); if (error) return json({ error: "google_authorization_denied" }, 400);
    const state = url.searchParams.get("state") ?? ""; const code = url.searchParams.get("code") ?? "";
    if (!await this.db.consumeOAuthState(state)) return json({ error: "invalid_oauth_state", message: "OAuth state is missing, expired, or already used" }, 400);
    if (!code) return json({ error: "missing_authorization_code" }, 400);
    try { return json({ ok: true, message: "Google Tasks authorization completed", ...(await this.google.exchangeCode(code)) }); } catch (caught) { return json({ error: "oauth_exchange_failed", message: safeError(caught, "Google OAuth exchange failed", this.env) }, caught instanceof AppError ? caught.status : 503); }
  }
}

export default {
  async fetch(request: Request, env: Env, _ctx: ExecutionContext): Promise<Response> {
    try {
      const app = new TasksApp(env); const url = new URL(request.url);
      if (request.method === "OPTIONS") return cors(new Response(null, { status: 204 }));
      if (url.pathname === "/healthz") return cors(json({ status: "ok", service: "poke-google-tasks" }));
      if (url.pathname === "/google/oauth" && request.method === "GET") return cors(await app.oauthStart());
      if (url.pathname === "/callback" && request.method === "GET") return cors(await app.oauthCallback(url));
      if (url.pathname === "/mcp" && request.method === "POST") return cors(await app.request(request));
      return cors(json({ error: "not_found", message: "Route not found" }, 404));
    } catch (error) {
      console.error("Tasks Worker request failed", error);
      return cors(json({ error: "internal_server_error", message: "Internal server error" }, 500));
    }
  },
};
