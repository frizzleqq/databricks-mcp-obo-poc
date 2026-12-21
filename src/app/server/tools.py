"""Read-only MCP tools. Every tool acts as the calling user via `user_client()`."""

from __future__ import annotations

import itertools
import os
from typing import Any

from databricks.sdk import WorkspaceClient
from databricks.sdk.service.sql import (
    Disposition,
    ExecuteStatementRequestOnWaitTimeout,
    Format,
    QueryTag,
    StatementParameterListItem,
    StatementState,
)
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from server.audit import AuditMiddleware
from server.auth import user_client
from server.guards import (
    BLOCKED_CATALOGS,
    DEFAULT_ROWS,
    MAX_LIST,
    MAX_ROWS,
    check_catalog,
    check_part,
    clamp,
    parse_full_name,
    quote_full_name,
)

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}

INSTRUCTIONS = """\
Read-only access to this Databricks workspace, acting as the signed-in user.
Results only include what that user is allowed to see. Use list_catalogs ->
list_schemas -> list_tables to browse, describe_table for descriptions, keys and
columns, and preview_table for a few sample rows. The system catalog is not
browsable; job tools (if present) read job history from system.lakeflow."""

MAX_DAYS = 365


def _enum(value: Any) -> str | None:
    return value.value if value is not None else None


def jobs_enabled() -> bool:
    return os.environ.get("ENABLE_JOB_TOOLS", "false").strip().lower() in {"1", "true", "yes"}


def run_sql(
    w: WorkspaceClient,
    statement: str,
    tool: str,
    params: dict[str, str] | None = None,
    row_limit: int = MAX_ROWS,
) -> list[dict]:
    """Run one read-only statement on the app's warehouse with the caller's token.

    Values are only ever passed as named parameters, never formatted into the
    statement text.
    """
    warehouse_id = os.environ.get("DATABRICKS_WAREHOUSE_ID")
    if not warehouse_id:
        raise ToolError("No SQL warehouse configured for this app (DATABRICKS_WAREHOUSE_ID).")
    resp = w.statement_execution.execute_statement(
        statement=statement,
        warehouse_id=warehouse_id,
        parameters=[
            StatementParameterListItem(name=k, value=v) for k, v in (params or {}).items()
        ]
        or None,
        wait_timeout="50s",
        on_wait_timeout=ExecuteStatementRequestOnWaitTimeout.CANCEL,
        disposition=Disposition.INLINE,
        format=Format.JSON_ARRAY,
        row_limit=row_limit,
        query_tags=[QueryTag(key="app", value="mcp-obo-poc"), QueryTag(key="tool", value=tool)],
    )
    state = resp.status.state if resp.status else None
    if state != StatementState.SUCCEEDED:
        detail = resp.status.error.message if resp.status and resp.status.error else ""
        raise ToolError(f"Query did not succeed ({_enum(state)}). {detail}".strip())
    columns = [c.name for c in (resp.manifest.schema.columns or [])]
    rows = (resp.result.data_array if resp.result else None) or []
    return [dict(zip(columns, row)) for row in rows[:row_limit]]


def _workspace_id(w: WorkspaceClient) -> str:
    """system.lakeflow is account-wide; results are limited to this workspace."""
    return str(w.config.workspace_id or w.get_workspace_id())


def build_server(enable_jobs: bool | None = None) -> FastMCP:
    mcp = FastMCP("databricks-obo-poc", instructions=INSTRUCTIONS)
    mcp.add_middleware(AuditMiddleware())

    # ---------------- identity ----------------

    @mcp.tool(annotations=READ_ONLY)
    def whoami() -> dict:
        """Return the Databricks identity this server is acting as (the calling user)."""
        me = user_client().current_user.me()
        return {
            "user_name": me.user_name,
            "display_name": me.display_name,
            "id": me.id,
        }

    # ---------------- Unity Catalog ----------------

    @mcp.tool(annotations=READ_ONLY)
    def list_catalogs() -> list[dict]:
        """List the Unity Catalog catalogs the calling user can see, with descriptions (max 200)."""
        catalogs = (
            c for c in user_client().catalogs.list() if (c.name or "").lower() not in BLOCKED_CATALOGS
        )
        return [
            {"name": c.name, "type": _enum(c.catalog_type), "comment": c.comment}
            for c in itertools.islice(catalogs, MAX_LIST)
        ]

    @mcp.tool(annotations=READ_ONLY)
    def list_schemas(catalog: str) -> list[dict]:
        """List schemas in a catalog, with descriptions (max 200)."""
        check_catalog(catalog)
        schemas = user_client().schemas.list(catalog_name=catalog)
        return [
            {"name": s.name, "full_name": s.full_name, "comment": s.comment}
            for s in itertools.islice(schemas, MAX_LIST)
        ]

    @mcp.tool(annotations=READ_ONLY)
    def list_tables(catalog: str, schema: str) -> list[dict]:
        """List tables and views in a schema, with descriptions (max 200)."""
        check_catalog(catalog)
        check_part(schema, "schema")
        tables = user_client().tables.list(catalog_name=catalog, schema_name=schema)
        return [
            {"full_name": t.full_name, "type": _enum(t.table_type), "comment": t.comment}
            for t in itertools.islice(tables, MAX_LIST)
        ]

    @mcp.tool(annotations=READ_ONLY)
    def describe_table(full_name: str) -> dict:
        """Describe a table: table and schema descriptions, owner, primary key,
        foreign keys, and columns with their descriptions.

        full_name = catalog.schema.table. Keys are informational Unity Catalog
        constraints (not enforced by Databricks).
        """
        catalog, schema, table = parse_full_name(full_name)
        w = user_client()
        t = w.tables.get(f"{catalog}.{schema}.{table}")
        s = w.schemas.get(f"{catalog}.{schema}")

        primary_key = None
        foreign_keys = []
        for c in t.table_constraints or []:
            if c.primary_key_constraint:
                pk = c.primary_key_constraint
                primary_key = {"name": pk.name, "columns": pk.child_columns}
            if c.foreign_key_constraint:
                fk = c.foreign_key_constraint
                foreign_keys.append({
                    "name": fk.name,
                    "columns": fk.child_columns,
                    "references_table": fk.parent_table,
                    "references_columns": fk.parent_columns,
                })
        pk_columns = set(primary_key["columns"]) if primary_key else set()

        return {
            "full_name": t.full_name,
            "type": _enum(t.table_type),
            "format": _enum(t.data_source_format),
            "owner": t.owner,
            "comment": t.comment,
            "schema": {"full_name": s.full_name, "comment": s.comment},
            "updated_at": t.updated_at,
            "primary_key": primary_key,
            "foreign_keys": foreign_keys,
            "columns": [
                {
                    "name": c.name,
                    "type": c.type_text,
                    "nullable": c.nullable,
                    "comment": c.comment,
                    "primary_key": c.name in pk_columns,
                }
                for c in (t.columns or [])
            ],
        }

    @mcp.tool(annotations=READ_ONLY)
    def preview_table(full_name: str, limit: int = DEFAULT_ROWS) -> dict:
        """Return up to `limit` sample rows (max 100) from a table, read as the calling user.

        full_name = catalog.schema.table. Runs on the app's SQL warehouse.
        """
        parts = parse_full_name(full_name)
        limit = clamp(limit, 1, MAX_ROWS)
        rows = run_sql(
            user_client(),
            f"SELECT * FROM {quote_full_name(parts)} LIMIT {limit}",
            tool="preview_table",
            row_limit=limit,
        )
        return {"full_name": ".".join(parts), "rows": rows, "row_cap": limit}

    # ---------------- Jobs (from system.lakeflow) ----------------
    # The Jobs REST API is not reachable with the forwarded user token (no Jobs
    # scope for Apps user authorization). These tools read the job system
    # tables instead, with the caller's token, so Unity Catalog decides who may
    # see them: by default only account admins have access to system.lakeflow.
    # Note: anyone granted access sees every job in the workspace, not only
    # jobs they have CAN VIEW on, and the data lags real time.

    if enable_jobs if enable_jobs is not None else jobs_enabled():

        @mcp.tool(annotations=READ_ONLY)
        def list_jobs(limit: int = 25, name_contains: str | None = None) -> list[dict]:
            """List jobs in this workspace from system.lakeflow.jobs (latest definition,
            deleted jobs excluded), most recently changed first.

            Requires SELECT on system.lakeflow. Data can lag by up to a few hours.
            """
            w = user_client()
            params = {"ws": _workspace_id(w)}
            name_filter = ""
            if name_contains:
                params["name"] = name_contains
                name_filter = "AND lower(name) LIKE concat('%', lower(:name), '%')"
            limit = clamp(limit, 1, MAX_LIST)
            return run_sql(
                w,
                f"""
                SELECT job_id, name, description, creator_user_name, run_as_user_name,
                       paused, create_time, change_time
                FROM (
                  SELECT * FROM system.lakeflow.jobs
                  WHERE workspace_id = :ws
                  QUALIFY row_number() OVER (PARTITION BY job_id ORDER BY change_time DESC) = 1
                )
                WHERE delete_time IS NULL {name_filter}
                ORDER BY change_time DESC
                LIMIT {limit}
                """,
                tool="list_jobs",
                params=params,
                row_limit=limit,
            )

        @mcp.tool(annotations=READ_ONLY)
        def list_job_runs(job_id: int, limit: int = 10, days: int = 30) -> list[dict]:
            """List recent runs of a job from system.lakeflow.job_run_timeline,
            newest first, within the last `days` days (max 365).

            Requires SELECT on system.lakeflow. Data can lag by up to a few hours.
            """
            w = user_client()
            limit = clamp(limit, 1, MAX_LIST)
            return run_sql(
                w,
                f"""
                SELECT run_id, any_value(run_name) AS run_name,
                       any_value(trigger_type) AS trigger_type,
                       any_value(run_type) AS run_type,
                       min(period_start_time) AS start_time,
                       max(period_end_time) AS end_time,
                       max_by(result_state, period_end_time) AS result_state,
                       max_by(termination_code, period_end_time) AS termination_code
                FROM system.lakeflow.job_run_timeline
                WHERE workspace_id = :ws AND job_id = :job_id
                  AND period_start_time >= current_timestamp() - make_dt_interval(CAST(:days AS INT))
                GROUP BY run_id
                ORDER BY start_time DESC
                LIMIT {limit}
                """,
                tool="list_job_runs",
                params={"ws": _workspace_id(w), "job_id": str(job_id),
                        "days": str(clamp(days, 1, MAX_DAYS))},
                row_limit=limit,
            )

        @mcp.tool(annotations=READ_ONLY)
        def get_job_run(run_id: int, days: int = 30) -> dict:
            """Get one job run and its task runs from system.lakeflow, searching the
            last `days` days (max 365).

            Requires SELECT on system.lakeflow. Data can lag by up to a few hours.
            """
            w = user_client()
            params = {"ws": _workspace_id(w), "run_id": str(run_id),
                      "days": str(clamp(days, 1, MAX_DAYS))}
            window = "period_start_time >= current_timestamp() - make_dt_interval(CAST(:days AS INT))"
            runs = run_sql(
                w,
                f"""
                SELECT run_id, any_value(job_id) AS job_id, any_value(run_name) AS run_name,
                       any_value(trigger_type) AS trigger_type,
                       min(period_start_time) AS start_time,
                       max(period_end_time) AS end_time,
                       max_by(result_state, period_end_time) AS result_state,
                       max_by(termination_code, period_end_time) AS termination_code
                FROM system.lakeflow.job_run_timeline
                WHERE workspace_id = :ws AND run_id = :run_id AND {window}
                GROUP BY run_id
                """,
                tool="get_job_run",
                params=params,
                row_limit=1,
            )
            if not runs:
                raise ToolError(
                    f"Run {run_id} not found in system.lakeflow for the last "
                    f"{params['days']} days (data can lag by a few hours)."
                )
            tasks = run_sql(
                w,
                f"""
                SELECT task_key, run_id AS task_run_id,
                       min(period_start_time) AS start_time,
                       max(period_end_time) AS end_time,
                       max_by(result_state, period_end_time) AS result_state,
                       max_by(termination_code, period_end_time) AS termination_code
                FROM system.lakeflow.job_task_run_timeline
                WHERE workspace_id = :ws AND job_run_id = :run_id AND {window}
                GROUP BY task_key, run_id
                ORDER BY start_time
                """,
                tool="get_job_run",
                params=params,
                row_limit=MAX_ROWS,
            )
            return {**runs[0], "tasks": tasks}

    return mcp
