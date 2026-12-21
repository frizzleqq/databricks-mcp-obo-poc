"""End-to-end tests over real HTTP: uvicorn + FastMCP client, with the
Databricks SDK replaced by a fake that records how it was built."""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
import uvicorn
from databricks.sdk.errors import PermissionDenied
from databricks.sdk.service.sql import StatementState
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from server import auth, main
from server.audit import audit_log
from server.tools import build_server

TOKEN = "dapi-SECRET-user-token"
EMAIL = "alice@example.com"


class FakeWorkspaceClient:
    """Stands in for databricks.sdk.WorkspaceClient."""

    instances: list[FakeWorkspaceClient] = []
    api = MagicMock()

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        FakeWorkspaceClient.instances.append(self)

    def __getattr__(self, name):
        return getattr(FakeWorkspaceClient.api, name)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve(app):
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    return server, thread, f"http://127.0.0.1:{port}"


@pytest.fixture(autouse=True)
def fake_sdk(monkeypatch):
    monkeypatch.setenv("DATABRICKS_HOST", "example.cloud.databricks.com")
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh-123")
    monkeypatch.setattr(auth, "WorkspaceClient", FakeWorkspaceClient)
    FakeWorkspaceClient.instances = []
    FakeWorkspaceClient.api = MagicMock()
    yield FakeWorkspaceClient.api


@pytest.fixture
def audit_lines():
    lines: list[str] = []

    class H(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    handler = H()
    audit_log.addHandler(handler)
    yield lines
    audit_log.removeHandler(handler)


@pytest.fixture(scope="module")
def base_url():
    mcp = build_server(enable_jobs=False)
    server, thread, url = _serve(mcp.http_app(path="/mcp", stateless_http=True))
    yield url
    server.should_exit = True
    thread.join(5)


def client(base_url, token: str | None = TOKEN):
    headers = {"x-forwarded-email": EMAIL}
    if token:
        headers["x-forwarded-access-token"] = token
    return Client(StreamableHttpTransport(f"{base_url}/mcp", headers=headers))


def events(lines):
    return [json.loads(line) for line in lines]


async def test_whoami_uses_the_callers_token(base_url, fake_sdk, audit_lines):
    fake_sdk.current_user.me.return_value = SimpleNamespace(
        user_name=EMAIL, display_name="Alice", id="42"
    )
    async with client(base_url) as c:
        result = await c.call_tool("whoami", {})

    assert result.data["user_name"] == EMAIL
    [built] = FakeWorkspaceClient.instances
    assert built.kwargs == {
        "host": "https://example.cloud.databricks.com",
        "token": TOKEN,
        "auth_type": "pat",
    }
    [event] = events(audit_lines)
    assert event["tool"] == "whoami" and event["user"] == EMAIL and event["outcome"] == "ok"
    assert "duration_ms" in event


async def test_missing_token_fails_closed(base_url, fake_sdk, audit_lines):
    async with client(base_url, token=None) as c:
        result = await c.call_tool("list_catalogs", {}, raise_on_error=False)

    assert result.is_error
    assert "No user token" in result.content[0].text
    assert FakeWorkspaceClient.instances == []  # no client, so no SP fallback
    [event] = events(audit_lines)
    assert event["outcome"] == "denied" and event["error_type"] == "MissingUserTokenError"


async def test_token_never_logged(base_url, fake_sdk, audit_lines, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    fake_sdk.catalogs.list.return_value = []
    async with client(base_url) as c:
        await c.call_tool("list_catalogs", {})

    captured = capsys.readouterr()
    everything = "\n".join(audit_lines) + captured.out + captured.err + caplog.text
    assert audit_lines and TOKEN not in everything


async def test_system_catalog_hidden_and_blocked(base_url, fake_sdk, audit_lines):
    fake_sdk.catalogs.list.return_value = [
        SimpleNamespace(name="main", catalog_type=None, comment=None),
        SimpleNamespace(name="system", catalog_type=None, comment=None),
    ]
    async with client(base_url) as c:
        listed = await c.call_tool("list_catalogs", {})
        blocked = await c.call_tool("list_tables", {"catalog": "system", "schema": "access"},
                                    raise_on_error=False)

    assert [x["name"] for x in listed.data] == ["main"]
    assert blocked.is_error
    fake_sdk.tables.list.assert_not_called()
    assert events(audit_lines)[-1]["outcome"] == "rejected"


async def test_preview_table_caps_rows(base_url, fake_sdk):
    fake_sdk.statement_execution.execute_statement.return_value = SimpleNamespace(
        status=SimpleNamespace(state=StatementState.SUCCEEDED, error=None),
        manifest=SimpleNamespace(schema=SimpleNamespace(columns=[SimpleNamespace(name="id")])),
        result=SimpleNamespace(data_array=[[str(i)] for i in range(150)]),
    )
    async with client(base_url) as c:
        result = await c.call_tool("preview_table", {"full_name": "main.sales.orders", "limit": 10000})

    kwargs = fake_sdk.statement_execution.execute_statement.call_args.kwargs
    assert kwargs["statement"] == "SELECT * FROM `main`.`sales`.`orders` LIMIT 100"
    assert kwargs["row_limit"] == 100 and kwargs["warehouse_id"] == "wh-123"
    assert len(result.data["rows"]) == 100


@pytest.mark.parametrize("name", ["main.sales", "main.sales.orders; DROP TABLE x", "system.access.audit"])
async def test_preview_table_rejects_bad_names(base_url, fake_sdk, name):
    async with client(base_url) as c:
        result = await c.call_tool("preview_table", {"full_name": name}, raise_on_error=False)
    assert result.is_error
    fake_sdk.statement_execution.execute_statement.assert_not_called()


async def test_permission_denied_is_reported_and_audited(base_url, fake_sdk, audit_lines):
    fake_sdk.tables.get.side_effect = PermissionDenied(
        "User does not have SELECT on Table 'main.hr.salaries'", error_code="PERMISSION_DENIED"
    )
    async with client(base_url) as c:
        result = await c.call_tool("describe_table", {"full_name": "main.hr.salaries"},
                                   raise_on_error=False)

    assert result.is_error and "PERMISSION_DENIED" in result.content[0].text
    [event] = events(audit_lines)
    assert event["outcome"] == "denied" and event["error_code"] == "PERMISSION_DENIED"


async def test_job_tools_hidden_when_disabled(base_url):
    async with client(base_url) as c:
        names = {t.name for t in await c.list_tools()}
    assert "list_jobs" not in names
    assert {"whoami", "list_catalogs", "preview_table"} <= names


async def test_job_tools_registered_when_enabled():
    names = {t.name for t in await build_server(enable_jobs=True).list_tools()}
    assert {"list_jobs", "list_job_runs", "get_job_run"} <= names


def test_connect_page():
    server, thread, url = _serve(main.app)
    try:
        resp = httpx.get(f"{url}/", headers={"x-forwarded-email": EMAIL})
        health = httpx.get(f"{url}/health")
    finally:
        server.should_exit = True
        thread.join(5)
    assert resp.status_code == 200
    assert EMAIL in resp.text and f"{url}/mcp" in resp.text and "whoami" in resp.text
    assert health.json() == {"status": "ok"}


# ---------------- table metadata ----------------

async def test_describe_table_returns_descriptions_and_keys(base_url, fake_sdk):
    col = lambda name, comment: SimpleNamespace(  # noqa: E731
        name=name, type_text="string", nullable=False, comment=comment
    )
    fake_sdk.tables.get.return_value = SimpleNamespace(
        full_name="main.gold.fact", table_type=None, data_source_format=None, owner="bob",
        comment="Daily facts", updated_at=1,
        columns=[col("day", "Date of the period"), col("machine_id", "Machine"), col("value", None)],
        table_constraints=[
            SimpleNamespace(
                primary_key_constraint=SimpleNamespace(name="pk_fact", child_columns=["day", "machine_id"]),
                foreign_key_constraint=None,
            ),
            SimpleNamespace(
                primary_key_constraint=None,
                foreign_key_constraint=SimpleNamespace(
                    name="fk_machine", child_columns=["machine_id"],
                    parent_table="main.gold.dim_machine", parent_columns=["machine_id"],
                ),
            ),
        ],
    )
    fake_sdk.schemas.get.return_value = SimpleNamespace(full_name="main.gold", comment="Business-ready data")

    async with client(base_url) as c:
        d = (await c.call_tool("describe_table", {"full_name": "main.gold.fact"})).data

    fake_sdk.schemas.get.assert_called_once_with("main.gold")
    assert d["comment"] == "Daily facts"
    assert d["schema"] == {"full_name": "main.gold", "comment": "Business-ready data"}
    assert d["primary_key"] == {"name": "pk_fact", "columns": ["day", "machine_id"]}
    assert d["foreign_keys"] == [{
        "name": "fk_machine", "columns": ["machine_id"],
        "references_table": "main.gold.dim_machine", "references_columns": ["machine_id"],
    }]
    assert [(x["name"], x["primary_key"], x["comment"]) for x in d["columns"]] == [
        ("day", True, "Date of the period"), ("machine_id", True, "Machine"), ("value", False, None),
    ]


# ---------------- jobs via system.lakeflow ----------------

@pytest.fixture(scope="module")
def jobs_url():
    mcp = build_server(enable_jobs=True)
    server, thread, url = _serve(mcp.http_app(path="/mcp", stateless_http=True))
    yield url
    server.should_exit = True
    thread.join(5)


def _sql_result(columns, rows):
    return SimpleNamespace(
        status=SimpleNamespace(state=StatementState.SUCCEEDED, error=None),
        manifest=SimpleNamespace(schema=SimpleNamespace(columns=[SimpleNamespace(name=n) for n in columns])),
        result=SimpleNamespace(data_array=rows),
    )


def _params(call):
    return {p.name: p.value for p in call.kwargs["parameters"]}


async def test_list_jobs_binds_parameters_and_scopes_to_workspace(jobs_url, fake_sdk):
    fake_sdk.config.workspace_id = "123"
    fake_sdk.statement_execution.execute_statement.return_value = _sql_result(
        ["job_id", "name"], [["1", "etl"]]
    )
    evil = "x' OR 1=1 --"
    async with client(jobs_url) as c:
        result = await c.call_tool("list_jobs", {"limit": 5000, "name_contains": evil})

    call = fake_sdk.statement_execution.execute_statement.call_args
    assert "system.lakeflow.jobs" in call.kwargs["statement"]
    assert evil not in call.kwargs["statement"]  # only ever a bound parameter
    assert _params(call) == {"ws": "123", "name": evil}
    assert "LIMIT 200" in call.kwargs["statement"]
    assert result.data == [{"job_id": "1", "name": "etl"}]


async def test_get_job_run_returns_run_with_tasks(jobs_url, fake_sdk):
    fake_sdk.config.workspace_id = "123"
    fake_sdk.statement_execution.execute_statement.side_effect = [
        _sql_result(["run_id", "result_state"], [["77", "SUCCEEDED"]]),
        _sql_result(["task_key", "result_state"], [["ingest", "SUCCEEDED"], ["load", "SUCCEEDED"]]),
    ]
    async with client(jobs_url) as c:
        run = (await c.call_tool("get_job_run", {"run_id": 77, "days": 9999})).data

    assert run["result_state"] == "SUCCEEDED" and [t["task_key"] for t in run["tasks"]] == ["ingest", "load"]
    first, second = fake_sdk.statement_execution.execute_statement.call_args_list
    assert _params(first) == {"ws": "123", "run_id": "77", "days": "365"}
    assert "job_task_run_timeline" in second.kwargs["statement"]


async def test_get_job_run_not_found(jobs_url, fake_sdk):
    fake_sdk.config.workspace_id = "123"
    fake_sdk.statement_execution.execute_statement.return_value = _sql_result(["run_id"], [])
    async with client(jobs_url) as c:
        result = await c.call_tool("get_job_run", {"run_id": 1}, raise_on_error=False)
    assert result.is_error and "not found" in result.content[0].text
