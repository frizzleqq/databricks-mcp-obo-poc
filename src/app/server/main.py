"""ASGI entry point: MCP at /mcp, connect page at /, health check at /health."""

from __future__ import annotations

import logging
import os

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from server import page
from server.tools import build_server

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

mcp = build_server()


@mcp.custom_route("/", methods=["GET"])
async def index(request: Request) -> HTMLResponse:
    tools = [(t.name, (t.description or "").split("\n")[0]) for t in await mcp.list_tools()]
    return HTMLResponse(page.render(request, sorted(tools)))


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


# Stateless: each request carries its own user token and needs no session
# affinity behind the Databricks Apps proxy.
app = mcp.http_app(path="/mcp", stateless_http=True)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("DATABRICKS_APP_PORT", "8000")))
