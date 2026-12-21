"""The app's landing page: how to connect an MCP client to this server."""

from __future__ import annotations

import os
from html import escape

from starlette.requests import Request

from server.auth import EMAIL_HEADER

SCOPES = [
    ("sql:restricted-query", "read-only preview queries on the app's SQL warehouse"),
    ("catalog.catalogs:read", "list catalogs"),
    ("catalog.schemas:read", "list schemas"),
    ("catalog.tables:read", "list and describe tables"),
    ("iam.current-user:read", "whoami"),
]


def _base_url(request: Request) -> str:
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "localhost")
    local = host.split(":")[0] in {"localhost", "127.0.0.1"}
    return f"{'http' if local else 'https'}://{host}"


def _code(text: str) -> str:
    return (
        '<div class="code"><button class="copy" type="button">Copy</button>'
        f"<pre><code>{escape(text)}</code></pre></div>"
    )


def render(request: Request, tools: list[tuple[str, str]]) -> str:
    base = _base_url(request)
    mcp_url = f"{base}/mcp"
    app_name = os.environ.get("DATABRICKS_APP_NAME", "mcp-obo-poc")
    workspace = os.environ.get("DATABRICKS_HOST", "<workspace-host>").removeprefix("https://")
    user = request.headers.get(EMAIL_HEADER)

    bearer = (
        f"claude mcp add --transport http databricks-obo {mcp_url} \\\n"
        '  --header "Authorization: Bearer $(databricks auth token '
        f'--host https://{workspace} | jq -r .access_token)"'
    )
    oauth = (
        f"claude mcp add --transport http databricks-obo {mcp_url} \\\n"
        "  --client-id <OAUTH_APP_CLIENT_ID> --callback-port 8765"
    )
    python = f"""\
# pip install databricks-sdk databricks-mcp
from databricks.sdk import WorkspaceClient
from databricks_mcp import DatabricksMCPClient

w = WorkspaceClient(host="https://{workspace}")   # uses your CLI login
client = DatabricksMCPClient(server_url="{mcp_url}", workspace_client=w)

print([t.name for t in client.list_tools()])
print(client.call_tool("whoami", {{}}))"""

    tool_rows = "".join(
        f"<tr><td><code>{escape(name)}</code></td><td>{escape(desc)}</td></tr>"
        for name, desc in tools
    )
    scope_rows = "".join(
        f"<tr><td><code>{escape(s)}</code></td><td>{escape(d)}</td></tr>" for s, d in SCOPES
    )
    who = (
        f"You are signed in as <strong>{escape(user)}</strong>. Tool calls you make "
        "will run with exactly your permissions."
        if user
        else "Open this page through the Databricks Apps URL to see who you are signed in as."
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(app_name)} · Databricks MCP server</title>
<style>
  :root {{ --fg:#1b1f24; --muted:#5b6470; --line:#e3e6ea; --bg:#fff; --soft:#f6f7f9; --accent:#1f6feb; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --fg:#e6e8eb; --muted:#9aa3ad; --line:#30363d; --bg:#0d1117; --soft:#161b22; --accent:#4c8dff; }}
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font:16px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif; color:var(--fg); background:var(--bg); }}
  main {{ max-width:46rem; margin:0 auto; padding:2.5rem 1.25rem 4rem; }}
  h1 {{ font-size:1.6rem; margin:0 0 .25rem; }}
  h2 {{ font-size:1.15rem; margin:2.25rem 0 .5rem; }}
  h3 {{ font-size:1rem; margin:1.5rem 0 .4rem; }}
  p, li {{ color:var(--fg); }}
  .muted {{ color:var(--muted); }}
  .url {{ display:flex; gap:.5rem; align-items:center; background:var(--soft); border:1px solid var(--line);
          border-radius:8px; padding:.6rem .8rem; font-family:ui-monospace,monospace; word-break:break-all; }}
  .code {{ position:relative; }}
  pre {{ background:var(--soft); border:1px solid var(--line); border-radius:8px; padding:.8rem 1rem;
         overflow-x:auto; font-size:.85rem; line-height:1.45; margin:.4rem 0 0; }}
  button.copy {{ position:absolute; top:.45rem; right:.45rem; font:inherit; font-size:.75rem; padding:.15rem .5rem;
                 border:1px solid var(--line); border-radius:6px; background:var(--bg); color:var(--fg); cursor:pointer; }}
  table {{ border-collapse:collapse; width:100%; font-size:.92rem; }}
  td {{ border-top:1px solid var(--line); padding:.4rem .5rem .4rem 0; vertical-align:top; }}
  code {{ font-family:ui-monospace,monospace; font-size:.88em; }}
  ol {{ padding-left:1.25rem; }}
</style>
</head>
<body>
<main>
  <h1>Databricks MCP server</h1>
  <p class="muted">Read-only access to Unity Catalog, acting as the signed-in user (on-behalf-of-user).</p>
  <p>{who}</p>

  <h2>MCP endpoint</h2>
  <div class="url">{escape(mcp_url)}</div>
  <p class="muted">Streamable HTTP transport. Callers need <code>CAN USE</code> on the app
  <code>{escape(app_name)}</code> and a Databricks OAuth token. Personal access tokens are not accepted.</p>

  <h2>Use it from Claude Code</h2>
  <h3>Option A: CLI token (quickest)</h3>
  <ol>
    <li>Log in once: <code>databricks auth login --host https://{escape(workspace)}</code></li>
    <li>Register the server:</li>
  </ol>
  {_code(bearer)}
  <p class="muted">The token is captured when you run the command and expires after about an hour.
  Run <code>claude mcp remove databricks-obo</code> and add it again to refresh.</p>

  <h3>Option B: OAuth sign-in (not yet verified in this PoC)</h3>
  <p>A workspace admin registers an OAuth app connection with redirect URL
  <code>http://localhost:8765/callback</code> and the scopes listed below. Then:</p>
  {_code(oauth)}
  <p class="muted">Claude Code opens a browser for you to sign in on first use.</p>

  <h3>Check that it works</h3>
  <p>Start <code>claude</code>, run <code>/mcp</code> to confirm <code>databricks-obo</code> is connected,
  then ask: <em>"Using databricks-obo, who am I and which catalogs can I see?"</em></p>

  <h2>Use it from Python</h2>
  {_code(python)}

  <h2>Tools</h2>
  <table>{tool_rows}</table>

  <h2>Permissions in effect</h2>
  <p>Every call uses the token Databricks forwards for <em>you</em>, limited to these scopes.
  Databricks blocks anything outside them, even if you have broader rights. The
  <code>system</code> catalog is never exposed. Each tool call is logged with your email,
  the tool name and its arguments (never the token).</p>
  <table>{scope_rows}</table>
</main>
<script>
  document.querySelectorAll("button.copy").forEach(b => b.addEventListener("click", async () => {{
    await navigator.clipboard.writeText(b.nextElementSibling.innerText);
    b.textContent = "Copied"; setTimeout(() => b.textContent = "Copy", 1500);
  }}));
</script>
</body>
</html>"""
