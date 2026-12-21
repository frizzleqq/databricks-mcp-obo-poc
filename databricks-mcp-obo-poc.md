# Task: PoC – Databricks MCP server with user identity (OBO)

## Goal

Build a proof of concept MCP server, hosted on **Databricks Apps**, that lets MCP clients (agents, Claude, Cursor, AI Playground) read Databricks information **as the calling user**. Each tool call must run with the user's own permissions, so nobody can see more than they could see themselves in the workspace.

Mechanism: Databricks Apps **user authorization** (on-behalf-of-user, OBO). Databricks forwards the signed-in user's downscoped token in the `x-forwarded-access-token` header; the server builds a per-request client from it.

## Scope

**In scope (read/list only)**

- Identity: who am I
- Unity Catalog: list catalogs, schemas, tables; describe a table; preview rows from a table via a SQL warehouse
- Jobs: list jobs, list runs of a job, get a single run

**Out of scope for the PoC**

- Any write, run, or delete operation
- `system.*` tables (they expose other users' activity)
- Caching, multi-workspace access, app-to-app token forwarding

## Tasks

### 1. Prerequisites
- [ ] Workspace admin enables **user authorization** for Databricks Apps
- [ ] Identify a SQL warehouse for the PoC; test users need `CAN USE` on it
- [ ] Prepare two test users (or groups) with **different** Unity Catalog grants and job permissions

### 2. Scaffold the app
- [ ] Create the app (name prefixed `mcp-` so AI Playground recognizes it): `databricks apps create mcp-obo-poc`
- [ ] Start from the **MCP Server (Starter)** template, or use the files below
- [ ] Server uses the **streamable HTTP** transport; endpoint is `https://<app-url>/mcp`

### 3. Configure authorization
- [ ] Add the SQL warehouse as an app resource with key `sql-warehouse`
- [ ] Add user authorization scopes (keep to the minimum):
  - `sql` – queries on the SQL warehouse
  - Unity Catalog read scopes for catalogs / schemas / tables (exact names as shown in the app's **Authorization** UI)
  - Defaults `iam.current-user:read`, `iam.access-control:read` (identity only)
- [ ] **Spike:** check whether the scope list offers access to the Jobs API. If not, document it, and either drop the job tools from the PoC or note what would be needed
- [ ] Restart the app after changing scopes
- [ ] Grant `CAN USE` on the app only to the PoC test group

### 4. Implement the auth layer
- [ ] One helper that reads `x-forwarded-access-token` and returns a user-scoped client
- [ ] **Fail closed:** missing token → error. Never fall back to the app's service principal for data tools
- [ ] Use the token only for the current request; never store or log it

### 5. Implement the read/list tools (see code below)
- [ ] `whoami`
- [ ] `list_catalogs`, `list_schemas`, `list_tables`, `describe_table`
- [ ] `preview_table` (validated identifier, hard row cap)
- [ ] `list_jobs`, `list_job_runs`, `get_job_run`
- [ ] Log user email (`x-forwarded-email`) + tool name for each call

### 6. Deploy
```bash
databricks sync . /Workspace/Users/<your-email>/mcp-obo-poc
databricks apps deploy mcp-obo-poc \
  --source-code-path /Workspace/Users/<your-email>/mcp-obo-poc
```

### 7. Test (see test plan below)

### 8. Write up findings
- [ ] What worked, scope gaps (especially Jobs), client compatibility (Claude, Cursor, AI Playground), recommendation for next phase

## Reference implementation

> Starting point only. Check package versions and API signatures against the current Databricks template and SDK docs.

### `app.yaml`

```yaml
command: ["python", "server.py"]

env:
  - name: DATABRICKS_WAREHOUSE_ID
    valueFrom: sql-warehouse   # app resource key
```

### `requirements.txt`

```text
fastmcp>=2.10
databricks-sdk
databricks-sql-connector
```

### `server.py`

```python
import itertools
import logging
import os
import re

from databricks import sql
from databricks.sdk import WorkspaceClient
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_request

log = logging.getLogger("mcp-obo-poc")
logging.basicConfig(level=logging.INFO)

HOST = os.environ["DATABRICKS_HOST"].removeprefix("https://")
WAREHOUSE_ID = os.environ["DATABRICKS_WAREHOUSE_ID"]
MAX_ROWS = 100
MAX_LIST = 200

mcp = FastMCP("databricks-obo-poc")


# ---------- auth layer: user identity only, fail closed ----------

def _user_token(tool: str) -> str:
    req = get_http_request()
    token = req.headers.get("x-forwarded-access-token")
    if not token:
        raise PermissionError("No user token forwarded. User authorization required.")
    log.info("tool=%s user=%s", tool, req.headers.get("x-forwarded-email", "unknown"))
    return token


def user_client(tool: str) -> WorkspaceClient:
    # auth_type="pat" makes the SDK use the user's token and ignore the app's
    # service principal credentials (DATABRICKS_CLIENT_ID/SECRET) in the env.
    return WorkspaceClient(host=f"https://{HOST}", token=_user_token(tool), auth_type="pat")


def user_sql(tool: str):
    return sql.connect(
        server_hostname=HOST,
        http_path=f"/sql/1.0/warehouses/{WAREHOUSE_ID}",
        access_token=_user_token(tool),
    )


# ---------- identity ----------

@mcp.tool
def whoami() -> dict:
    """Return the identity the server is acting as."""
    me = user_client("whoami").current_user.me()
    return {"user_name": me.user_name, "display_name": me.display_name}


# ---------- Unity Catalog ----------

@mcp.tool
def list_catalogs() -> list[str]:
    """List catalogs the user can see."""
    w = user_client("list_catalogs")
    return [c.name for c in itertools.islice(w.catalogs.list(), MAX_LIST)]


@mcp.tool
def list_schemas(catalog: str) -> list[str]:
    """List schemas in a catalog."""
    w = user_client("list_schemas")
    return [s.name for s in itertools.islice(w.schemas.list(catalog_name=catalog), MAX_LIST)]


@mcp.tool
def list_tables(catalog: str, schema: str) -> list[dict]:
    """List tables in a schema."""
    w = user_client("list_tables")
    tables = w.tables.list(catalog_name=catalog, schema_name=schema)
    return [
        {"name": t.full_name, "type": t.table_type.value if t.table_type else None}
        for t in itertools.islice(tables, MAX_LIST)
    ]


@mcp.tool
def describe_table(full_name: str) -> dict:
    """Describe a table: columns, owner, comment. full_name = catalog.schema.table"""
    t = user_client("describe_table").tables.get(full_name)
    return {
        "name": t.full_name,
        "owner": t.owner,
        "comment": t.comment,
        "columns": [{"name": c.name, "type": c.type_text, "comment": c.comment}
                    for c in (t.columns or [])],
    }


_IDENT = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")


@mcp.tool
def preview_table(full_name: str, limit: int = 20) -> list[dict]:
    """Return up to `limit` rows (max 100) from a table, as the calling user."""
    if not _IDENT.match(full_name):
        raise ValueError("full_name must be catalog.schema.table")
    quoted = ".".join(f"`{p}`" for p in full_name.split("."))
    limit = max(1, min(limit, MAX_ROWS))
    with user_sql("preview_table") as conn, conn.cursor() as cur:
        cur.execute(f"SELECT * FROM {quoted} LIMIT {limit}")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


# ---------- Jobs (depends on the scope spike in task 3) ----------

@mcp.tool
def list_jobs(limit: int = 25) -> list[dict]:
    """List jobs the user can view."""
    w = user_client("list_jobs")
    jobs = itertools.islice(w.jobs.list(), max(1, min(limit, MAX_LIST)))
    return [{"job_id": j.job_id, "name": j.settings.name if j.settings else None}
            for j in jobs]


@mcp.tool
def list_job_runs(job_id: int, limit: int = 10) -> list[dict]:
    """List recent runs of a job."""
    w = user_client("list_job_runs")
    runs = itertools.islice(w.jobs.list_runs(job_id=job_id), max(1, min(limit, MAX_LIST)))
    return [
        {
            "run_id": r.run_id,
            "start_time": r.start_time,
            "state": r.state.life_cycle_state.value if r.state and r.state.life_cycle_state else None,
            "result": r.state.result_state.value if r.state and r.state.result_state else None,
        }
        for r in runs
    ]


@mcp.tool
def get_job_run(run_id: int) -> dict:
    """Get details of a single job run."""
    r = user_client("get_job_run").jobs.get_run(run_id)
    return {
        "run_id": r.run_id,
        "job_id": r.job_id,
        "run_page_url": r.run_page_url,
        "state": r.state.as_dict() if r.state else None,
        "tasks": [{"task_key": t.task_key,
                   "state": t.state.as_dict() if t.state else None}
                  for t in (r.tasks or [])],
    }


if __name__ == "__main__":
    port = int(os.environ.get("DATABRICKS_APP_PORT", "8000"))
    mcp.run(transport="http", host="0.0.0.0", port=port, path="/mcp")
```

### Client smoke test (local, using your CLI profile)

```python
from databricks.sdk import WorkspaceClient
from databricks_mcp import DatabricksMCPClient

w = WorkspaceClient(profile="DEFAULT")
client = DatabricksMCPClient(server_url="https://<app-url>/mcp", workspace_client=w)

print([t.name for t in client.list_tools()])
print(client.call_tool("whoami", {}))
print(client.call_tool("list_catalogs", {}))
```

## Test plan

| # | Test | Expected |
|---|------|----------|
| 1 | `whoami` as user A, then as user B | Each returns their own identity, never the service principal |
| 2 | `list_catalogs` / `list_tables` as A vs B | Results differ in line with each user's UC grants |
| 3 | `preview_table` on a table only A can read, called as B | Permission error from Unity Catalog |
| 4 | `list_jobs` / `get_job_run` as A vs B | Each sees only jobs/runs they have view permission on (if Jobs scope available) |
| 5 | Request with no forwarded token | Tool fails with `PermissionError`, no data returned |
| 6 | Tool needing a scope not granted | Call is blocked by Databricks even if the user has permission |
| 7 | `preview_table` with `limit=10000` or a malformed name | Capped at 100 rows / rejected |
| 8 | Logs | Show user email + tool name; no tokens |
| 9 | Query history on the warehouse | Queries attributed to the calling user, not the app |
| 10 | Connect from Claude / Cursor / AI Playground | Document which clients complete the OAuth flow |

## Acceptance criteria

- All tools run as the calling user; no code path uses the app's service principal for data
- Tests 1–9 pass
- Findings documented: scope gaps (especially Jobs), client compatibility, next-step recommendation

## Known risks / notes

- The forwarded token is valid only in the workspace where the app runs.
- Forwarding a user token from one Databricks App to another is unreliable; clients should call the MCP app directly.
- Some external MCP clients require Dynamic Client Registration, which isn't supported for some Databricks MCP OAuth setups; verify early.
- Do not expose `system.*` tables through the app's service principal: they include every user's activity.
