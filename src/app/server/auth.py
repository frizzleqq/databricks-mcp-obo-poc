"""User-identity auth layer.

Every data access in this server goes through `user_client()`, which is built
from the token Databricks Apps forwards for the signed-in user
(`x-forwarded-access-token`). There is deliberately no fallback to the app's
service principal: if the header is missing, the call fails.

The token is used only for the current request. It is never stored, cached
or logged.
"""

from __future__ import annotations

import os

from databricks.sdk import WorkspaceClient
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request

TOKEN_HEADER = "x-forwarded-access-token"
EMAIL_HEADER = "x-forwarded-email"


class MissingUserTokenError(ToolError):
    """Raised when a request arrives without a forwarded user token."""


def user_token() -> str:
    """Return the caller's forwarded token, or fail closed."""
    try:
        request = get_http_request()
    except RuntimeError:  # not inside an HTTP request (e.g. stdio, tests)
        request = None
    token = request.headers.get(TOKEN_HEADER) if request is not None else None
    if not token:
        raise MissingUserTokenError(
            "No user token was forwarded. This server only acts on behalf of the "
            "signed-in user; enable user authorization on the app and call it "
            "through the Databricks Apps URL."
        )
    return token


def workspace_host() -> str:
    host = os.environ.get("DATABRICKS_HOST", "").strip()
    if not host:
        raise RuntimeError("DATABRICKS_HOST is not set")
    return host if host.startswith("https://") else f"https://{host.removeprefix('http://')}"


def user_client() -> WorkspaceClient:
    """A WorkspaceClient that acts strictly as the calling user.

    `auth_type="pat"` pins the SDK to the given bearer token, so the service
    principal credentials Databricks Apps injects (DATABRICKS_CLIENT_ID /
    DATABRICKS_CLIENT_SECRET) are never picked up.
    """
    return WorkspaceClient(host=workspace_host(), token=user_token(), auth_type="pat")
