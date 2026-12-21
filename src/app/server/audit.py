"""Per-call audit logging.

One JSON line per tool call on stdout (visible with `databricks apps logs`).
An MCP server never sees the user's prompt, only the tool name and the
arguments the client chose, so that is what is recorded.

Never logged: the forwarded token, or any header other than the identity
headers listed below.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from datetime import UTC, datetime
from typing import Any

from databricks.sdk.errors import DatabricksError, PermissionDenied, Unauthenticated
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import Middleware, MiddlewareContext

from server.auth import EMAIL_HEADER, MissingUserTokenError
from server.guards import GuardError

MAX_ARG_CHARS = 200

audit_log = logging.getLogger("mcp_obo.audit")
if not audit_log.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(message)s"))
    audit_log.addHandler(_handler)
    audit_log.setLevel(logging.INFO)
    audit_log.propagate = False


def _truncate(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= MAX_ARG_CHARS else text[:MAX_ARG_CHARS] + "…"


def _databricks_cause(exc: BaseException) -> DatabricksError | None:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, DatabricksError):
            return cur
        seen.add(id(cur))
        cur = cur.__cause__ or cur.__context__
    return None


def _result_count(result: Any) -> int | None:
    data = getattr(result, "structured_content", None)
    if isinstance(data, dict):
        inner = data.get("result", data)
        if isinstance(inner, list):
            return len(inner)
        if isinstance(inner, dict):
            for key in ("rows", "items"):
                if isinstance(inner.get(key), list):
                    return len(inner[key])
    return None


def emit(event: dict[str, Any]) -> None:
    audit_log.info(json.dumps(event, default=str, ensure_ascii=False))


class AuditMiddleware(Middleware):
    """Logs every tool call and turns Databricks API errors into clear tool errors."""

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        headers = get_http_headers(include={EMAIL_HEADER})
        params = context.message
        event: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "event": "tool_call",
            "tool": params.name,
            "user": headers.get(EMAIL_HEADER, "unknown"),
            "request_id": headers.get("x-request-id"),
            "args": {k: _truncate(v) for k, v in (params.arguments or {}).items()},
        }
        start = time.perf_counter()
        try:
            result = await call_next(context)
        except Exception as exc:
            db_err = _databricks_cause(exc)
            if isinstance(exc, MissingUserTokenError) or isinstance(
                db_err, (PermissionDenied, Unauthenticated)
            ):
                event["outcome"] = "denied"
            elif isinstance(exc, GuardError):
                event["outcome"] = "rejected"
            else:
                event["outcome"] = "error"
            event["error_type"] = type(db_err or exc).__name__
            if db_err is not None:
                event["error_code"] = db_err.error_code
            event["duration_ms"] = round((time.perf_counter() - start) * 1000)
            emit(event)
            if db_err is not None:  # FastMCP has already wrapped it in a ToolError
                code = db_err.error_code or type(db_err).__name__
                # The SDK appends "Config: host=..., account_id=..." to some
                # errors; that is debugging detail, not for MCP clients.
                message = str(db_err).split(". Config: ")[0]
                raise ToolError(f"Databricks {code}: {message}") from exc
            raise
        event["outcome"] = "ok"
        event["result_count"] = _result_count(result)
        event["duration_ms"] = round((time.perf_counter() - start) * 1000)
        emit(event)
        return result
