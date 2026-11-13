# Poke Google Tasks MCP server

This service exposes Google Tasks to Poke through a small MCP JSON-RPC server. It keeps a local SQLite cache and an operation queue, so task creates, edits, completions, reopens, and deletes are retained while Google is unavailable.

## What existed before implementation

The repository was an initial starter containing only this README and `.gitignore`. There was no server, endpoint, OAuth implementation, Render configuration, Dockerfile, build command, start command, or environment-variable contract. Therefore there were no existing routes or deployment commands to rename or preserve. The new service keeps the requested conventional routes: `/mcp`, `/healthz`, `/google/oauth`, and `/callback`.

## Endpoints

- `POST /mcp` — MCP Streamable HTTP JSON request/response endpoint.
- `GET /healthz` — always returns HTTP 200 JSON without requiring Google OAuth.
- `GET /google/oauth` — starts Google authorization.
- `GET /callback` — validates OAuth state and exchanges the authorization code.

MCP and OAuth errors are JSON; the service does not return an HTML error page for these routes.

## Poke setup

Set Poke's MCP server URL to:

```text
https://YOUR-RENDER-SERVICE.onrender.com/mcp
```

Authentication uses the standard header form:

```text
Authorization: Bearer YOUR_MCP_BEARER_TOKEN
```

Poke should be configured with the raw token value. The server adds/validates the `Bearer` scheme in the HTTP `Authorization` header; do not include the word `Bearer` inside the environment-variable value.

The MCP server advertises these tools:

- `list_task_lists`
- `list_tasks`
- `create_task`
- `update_task`
- `complete_task`
- `reopen_task`
- `delete_task`
- `sync_tasks`

Use `task_list_id` from `list_task_lists` for task operations. Active tasks are returned by default; pass `include_completed: true` to `list_tasks` when completed tasks are needed for reconciliation.

## Render environment variables

Required for a fully configured service:

| Variable | Value |
| --- | --- |
| `MCP_BEARER_TOKEN` | A long random token used by Poke. `MCP_AUTH_TOKEN` is accepted as a backwards-compatible alternative if that is the variable already in use. |
| `GOOGLE_CLIENT_ID` | OAuth 2.0 Web application client ID from Google Cloud. |
| `GOOGLE_CLIENT_SECRET` | OAuth 2.0 Web application client secret. |
| `GOOGLE_REDIRECT_URI` | The exact public callback URL, for example `https://poke-tasks.onrender.com/callback`. |

Optional:

| Variable | Value |
| --- | --- |
| `GOOGLE_REFRESH_TOKEN` | An existing Google OAuth refresh token. If omitted, authorize through `/google/oauth`; the returned refresh token is stored in the local database. |
| `TASKS_DB_PATH` | Persistent database path. Use `/var/data/tasks.db` when a Render persistent disk is mounted at `/var/data`. Defaults to `data/tasks.db`. |
| `LOG_LEVEL` | Logging level, normally `INFO`. |
| `PORT` | Supplied by Render automatically. The service uses it and binds to `0.0.0.0`. |

Do not add quotes around values in Render's environment-variable editor. The application startup check reports missing variable names only; it never prints client secrets, refresh tokens, bearer tokens, or authorization codes.

## Google Cloud configuration

1. Enable the **Google Tasks API** in the same Google Cloud project as the OAuth client.
2. Create an OAuth client of type **Web application**.
3. Add this exact authorized redirect URI to that client:

   ```text
   https://YOUR-RENDER-SERVICE.onrender.com/callback
   ```

   The scheme, hostname, path, and trailing slash must exactly match `GOOGLE_REDIRECT_URI`. For local development, register the exact local URI you use, such as `http://localhost:10000/callback`.
4. The server requests only this Google Tasks scope:

   ```text
   https://www.googleapis.com/auth/tasks
   ```

Open `https://YOUR-RENDER-SERVICE.onrender.com/google/oauth` in a browser after the Render variables are set. Google redirects back to `/callback`; the server stores the refresh token and refreshes access tokens automatically when they expire.

## Render deployment

There was no existing Dockerfile, build command, or start command in the repository. The smallest self-contained deployment added here is:

- Dockerfile: `python:3.12-slim`, installs the empty runtime requirements file, and starts `python app.py`.
- Render service type: Docker web service.
- Health check path: `/healthz`.
- The process binds to `0.0.0.0:$PORT`.

For durable offline data and a durable queued-operation log, add a Render persistent disk mounted at `/var/data` and set `TASKS_DB_PATH=/var/data/tasks.db`. Without a persistent disk, the service still queues and retries during a running instance, but Render can discard local state during a redeploy or restart.

The included `render.yaml` is intentionally minimal. Set secrets in the Render dashboard or a secret group, never in the repository. Do not commit `.env`, database files, OAuth client JSON files, or refresh tokens.

## Local development

PowerShell:

```powershell
$env:MCP_BEARER_TOKEN = "replace-with-a-long-random-token"
$env:GOOGLE_CLIENT_ID = "your-client-id"
$env:GOOGLE_CLIENT_SECRET = "your-client-secret"
$env:GOOGLE_REDIRECT_URI = "http://localhost:10000/callback"
$env:TASKS_DB_PATH = "data/tasks.db"
python app.py
```

Then open `http://localhost:10000/google/oauth`. Run tests with:

```text
python -m unittest discover -s tests -v
```

The application uses only Python's standard library. No local credential file is required.

## Offline and conflict behavior

Every local write is committed to SQLite before a Google request is attempted. Failed writes remain in `pending_ops` and are retried with bounded exponential backoff. `sync_tasks` can force a push/pull cycle; normal task operations also attempt queued work.

Create retries are duplicate-safe: the server adds a deterministic, non-secret marker to the Google task notes and searches for that marker before inserting. A retry after a lost network response therefore adopts the existing Google task instead of creating another one.

Conflict rule: a local task with a pending write wins until that queued write succeeds. Remote changes are then accepted on the next pull. A remote change with no pending local write replaces the local cache. This is deterministic, and `updated` timestamps are retained for audit/debugging.

Completed tasks remain in SQLite and Google synchronization uses completed/hidden task results, but normal `list_tasks` output hides them.

## Troubleshooting

**`redirect_uri_mismatch`** — Compare `GOOGLE_REDIRECT_URI` with the authorized redirect URI in Google Cloud character-for-character. Use `/callback`, not `/google/oauth`, and check scheme, hostname, port, and trailing slash.

**HTTP 401 from `/mcp`** — Configure Poke with the raw `MCP_BEARER_TOKEN` value and let it send `Authorization: Bearer <value>`. Check for whitespace and make sure the Render service has been redeployed after changing the variable.

**HTTP 404** — The Poke URL must end in `/mcp`. The OAuth callback must end in `/callback`. `/healthz` is the health check and is not an MCP endpoint.

**Expired or invalid Google token** — Access tokens are refreshed automatically using `GOOGLE_REFRESH_TOKEN` or the token saved during `/google/oauth`. If Google reports that the refresh token is invalid or revoked, visit `/google/oauth` again and keep the database on the persistent disk.

**Tasks appear offline** — Google errors do not discard local data. Inspect the MCP response's `offline`, `pending`, and `error` fields, then call `sync_tasks` after Google connectivity and OAuth are restored.

## Cloudflare Workers deployment

The repository includes a TypeScript Worker rewrite in `src/worker.ts`. It keeps the same MCP tools and OAuth routes, replaces local SQLite with Cloudflare D1, and processes queued synchronization work when requests arrive instead of using a background Python thread. Run the migration in `migrations/0001_initial.sql`, set the D1 database ID in `wrangler.jsonc`, add the Google and MCP secrets with Wrangler, then deploy with `npm run deploy`.

The Worker endpoint is `POST /mcp` and health is `GET /healthz`. It does not need a keepalive pinger. The original Python/Render files remain as a rollback reference until the Worker deployment is verified.
