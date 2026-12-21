# Databricks MCP server, on behalf of the user (PoC)

A read-only [MCP](https://modelcontextprotocol.io) server hosted on Databricks Apps.
MCP clients (Claude Code, Cursor, AI Playground, Python agents) can browse Unity
Catalog **as the calling user**: every tool call uses the token Databricks
forwards for that user (`x-forwarded-access-token`), so nobody sees more than
they could see in the workspace. There is no fallback to the app's service
principal; a call without a user token fails.

## What this PoC sets out to prove

That we can run **our own read-only MCP server** on Databricks that acts with
**each user's own identity**, so AI clients get exactly the user's permissions,
no more and no less.

| # | Claim | Status |
|---|---|---|
| 1 | A self-built MCP server (Python, FastMCP) can be hosted on Databricks Apps and used by MCP clients | ✅ proven |
| 2 | Every call runs **as the calling user**, not as the app's service principal | ✅ proven (`whoami`, warehouse query history) |
| 3 | Users only see what their own Unity Catalog grants allow; Databricks enforces this, not our code | ✅ proven for one user; two-user comparison still open |
| 4 | The server can't be used to change anything: read-only in the code **and** in the token's scopes (`:read` catalog scopes, `sql:restricted-query`) | ✅ code and scopes in place; a write attempt has not been tested |
| 5 | No user token means no data: the server never falls back to its own identity | ✅ proven |
| 6 | Every tool call is traceable to a person (audit log), without logging secrets | ✅ proven |
| 7 | The approach covers the information people need: Unity Catalog metadata, sample rows, jobs | ⚠️ Unity Catalog fully; jobs only through `system.lakeflow` (see [Jobs](#jobs)) |
| 8 | Common AI clients can connect (Claude Code, Cursor, AI Playground) | ⏳ Python MCP client works; others still to test |

### How it works

![How the MCP server acts as the user](docs/architecture.png)

<sub>Diagram source: [`docs/architecture.svg`](docs/architecture.svg) (re-render with `magick -density 192 -background white docs/architecture.svg docs/architecture.png`).</sub>

1. The user's MCP client calls the app with the user's OAuth token.
2. The Databricks Apps proxy signs the user in, checks they have `CAN USE` on
   the app, and forwards a token **for that user**, limited to the scopes the app
   declares (`x-forwarded-access-token`).
3. For each tool call, the server builds a Databricks client from that token
   alone, so Unity Catalog applies the user's own grants and records the user
   in query history.
4. The server logs who called which tool. The app's own service principal is
   never used to read data.

## Tools

| Tool | What it does |
|---|---|
| `whoami` | The identity the server is acting as |
| `list_catalogs` / `list_schemas` / `list_tables` | Browse Unity Catalog (max 200 items) |
| `describe_table` | Table and schema descriptions, owner, primary key, foreign keys, columns with descriptions |
| `preview_table` | Up to 100 sample rows via the SQL warehouse, run as the user |
| `list_jobs` / `list_job_runs` / `get_job_run` | Jobs, runs and task runs from `system.lakeflow` (see Jobs below) |

Guards: names must be `catalog.schema.table` with letters, digits, `_`, `-`
(backtick-quoted in SQL); the `system` catalog can't be browsed or previewed; row
and list caps. The job tools run fixed queries; user input is only passed as bound
SQL parameters.

### Jobs

The Jobs REST API can't be reached with the forwarded user token (there is no
Jobs scope for Apps user authorization). The job tools therefore query
`system.lakeflow.jobs`, `job_run_timeline` and `job_task_run_timeline` with the
caller's token, limited to this workspace. What that means:

- **Who can use them:** whoever has `SELECT` on `system.lakeflow`. Today that is
  only account admins; everyone else gets a Unity Catalog permission error.
- **What they see:** every job in the workspace, not only jobs they have
  `CAN VIEW` on. Grant `system.lakeflow` only to groups for whom that is acceptable.
- **Freshness:** system tables lag behind real time (typically minutes to a few hours).
- **Speed:** 2–5 s per call (SQL on the warehouse).
- Turn them off with `ENABLE_JOB_TOOLS=false` in `src/app/app.yaml`.

## Layout

```
src/app/                  deployed app (source_code_path)
  app.yaml                start command, env (warehouse via valueFrom)
  requirements.txt
  server/main.py          ASGI app: /mcp, / (connect page), /health
  server/auth.py          forwarded token -> per-request WorkspaceClient (fail closed)
  server/tools.py         MCP tools
  server/guards.py        validation and caps
  server/audit.py         one JSON log line per tool call
  server/page.py          connect page
resources/mcp_obo_poc.app.yml   app, user_api_scopes, SQL warehouse resource
tests/                    pytest (unit + end-to-end over HTTP with a fake SDK)
```

## Develop and test

```bash
uv sync
uv run pytest
```

Run locally against a real workspace. Pass your own token as the forwarded
header; the server has no local bypass:

```bash
cd src/app
DATABRICKS_HOST=https://<workspace> DATABRICKS_WAREHOUSE_ID=<id> \
  ../../.venv/bin/python -m server.main      # listens on :8000
# client: header x-forwarded-access-token: $(databricks auth token -p <profile> | jq -r .access_token)
```

## Deploy

The workspace isn't in the repo. Either pass `--profile <profile>` (or set
`DATABRICKS_HOST`), or set it once in a git-ignored local file:

```bash
cp databricks.local.yml.example databricks.local.yml   # then fill in your workspace host
databricks bundle deploy -t dev
databricks bundle run mcp_obo_poc -t dev
```

| Target | App name | Notes |
|---|---|---|
| `dev` | `mcp-obo-poc-dev` | development mode |
| `prod` | `mcp-obo-poc` | |

Both names keep the `mcp-` prefix that AI Playground looks for. The warehouse
is the `warehouse_id` variable, looked up by the name "Serverless Starter
Warehouse"; override it per target in `databricks.local.yml`. Deployments and the
prod `CAN MANAGE` grant use whoever runs the deploy
(`${workspace.current_user.userName}`).

Access: `group_etl` has `CAN USE` on the app (the `permissions:` block in
`resources/mcp_obo_poc.app.yml`). Callers also need `CAN USE` on the warehouse
for `preview_table`; today all workspace `users` have it.

## Connect a client

Open the app URL in a browser: the landing page shows the exact MCP endpoint
and copy-paste setup for Claude Code and Python. In short:

```bash
claude mcp add --transport http databricks-obo https://<app-url>/mcp \
  --header "Authorization: Bearer $(databricks auth token --host https://<workspace> | jq -r .access_token)"
```

The CLI token expires after about an hour; re-add the server to refresh it.

## Audit log

Each tool call writes one JSON line to stdout (`databricks apps logs <app>`):

```json
{"ts": "...", "event": "tool_call", "tool": "preview_table", "user": "alice@example.com",
 "request_id": "...", "args": {"full_name": "samples.nyctaxi.trips", "limit": 2},
 "outcome": "ok", "result_count": 2, "duration_ms": 1912}
```

`outcome` is `ok`, `denied` (no token, or 401/403 from Databricks), `rejected`
(blocked by this server's guards) or `error`. Tokens and other headers are never
logged. An MCP server never receives the user's prompt, only the tool calls the
client makes, so prompts can't be logged here.

## Findings (2026-12-21, dev deployment)

Verified on `mcp-obo-poc-dev` by calling `/mcp` with a CLI OAuth token, which
the Apps proxy exchanges for the downscoped user token:

| Test | Result |
|---|---|
| `whoami` returns the caller | ✅ returns the user, not the app service principal |
| Unity Catalog permissions and scopes enforced | ✅ Unity Catalog errors are passed through (e.g. `TABLE_DOES_NOT_EXIST`); calls outside the app's scopes are blocked (see Jobs) |
| Jobs via REST API | ❌ **blocked**: `403 Provided OAuth token does not have required scopes: jobs`. Apps user authorization has no Jobs scope; requesting `jobs` is rejected as "not a valid scope" |
| Jobs via `system.lakeflow` | ✅ works for an account admin: `list_jobs` returns exactly the 19 live jobs the Jobs API lists; runs and task runs match. Not yet tested as a non-admin (expected: permission error) |
| No token | ✅ the proxy redirects unauthenticated requests to OAuth login; the server also fails closed (unit-tested) |
| Row cap, malformed names | ✅ capped at 100; rejected before any Databricks call |
| Audit log | ✅ email, tool, args and outcome per call; no token material found |
| Warehouse query history | ✅ `preview_table` queries are attributed to the calling user (`user_name` and `executed_as`) |
| Two users with different grants see different results | ⏳ needs two test users |
| Clients | ⏳ Python MCP client and the bearer-token route work; Claude Code needs a manual run, and Cursor / AI Playground are not tested yet |

Scopes: the app requests `sql:restricted-query` (read-only SQL) rather than
`sql`, so read-only SQL is enforced by Databricks, not only by this code.
`preview_table` works with it (verified 2026-12-21). The write-blocking itself is
not tested here, because the server has no code path that issues writes.

Other notes:
- Latency is about 200–250 ms per metadata tool inside the app. `preview_table`
  takes about 2 s on a warm serverless warehouse and about 9 s from cold.
- `databricks-sdk` 0.179 makes an unauthenticated `/.well-known/databricks-config`
  request every time a client is built (once per tool call here). That's fine
  for a PoC. If latency matters, cache the host metadata or use one shared
  client with a per-request credentials provider.
- Not tested: whether a catch-all scope such as `all-apis` is accepted. Even if
  it is, it would undo the point of downscoped tokens.

**Next steps:** decide who gets `SELECT` on `system.lakeflow` (it shows every
job in the workspace), test as a non-admin member of `group_etl`, compare two
users with different grants, try Claude Code, Cursor and AI Playground, and
register an OAuth app connection so Claude Code and Cursor can sign in without
pasting tokens.
