import pytest
from fastmcp.exceptions import ToolError

from server import auth
from server.guards import check_catalog, clamp, parse_full_name, quote_full_name


@pytest.mark.parametrize("name", ["main.default.trips", "my-cat.s_1.T-2"])
def test_parse_full_name_accepts_valid(name):
    assert ".".join(parse_full_name(name)) == name


@pytest.mark.parametrize(
    "name",
    [
        "a.b",
        "a.b.c.d",
        "a.b.c; DROP TABLE x",
        "a.b.`c`",
        "a.b.c d",
        "a..c",
    ],
)
def test_parse_full_name_rejects_malformed(name):
    with pytest.raises(ToolError):
        parse_full_name(name)


@pytest.mark.parametrize("catalog", ["system", "SYSTEM", "System"])
def test_system_catalog_blocked(catalog):
    with pytest.raises(ToolError, match="not exposed"):
        check_catalog(catalog)
    with pytest.raises(ToolError, match="not exposed"):
        parse_full_name(f"{catalog}.access.audit")


def test_quote_and_clamp():
    assert quote_full_name(("a-b", "c", "d")) == "`a-b`.`c`.`d`"
    assert clamp(10_000, 1, 100) == 100
    assert clamp(-5, 1, 100) == 1


def test_user_client_uses_only_the_forwarded_token(monkeypatch, tmp_path):
    """Even with the app's service principal credentials in the env, the
    client authenticates with the user's token."""
    monkeypatch.setenv("DATABRICKS_HOST", "example.cloud.databricks.com")
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "sp-client-id")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "sp-secret")
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(tmp_path / "none.cfg"))
    monkeypatch.setattr(auth, "user_token", lambda: "user-token-123")
    # The SDK probes {host}/.well-known/databricks-config while building the
    # config; the test host is fake, so skip that network call.
    from databricks.sdk.config import Config

    monkeypatch.setattr(Config, "_resolve_host_metadata", lambda self: None)

    w = auth.user_client()

    assert w.config.auth_type == "pat"
    assert w.config.token == "user-token-123"
    assert w.config.host == "https://example.cloud.databricks.com"
    assert w.config.authenticate()["Authorization"] == "Bearer user-token-123"


def test_user_token_fails_closed_outside_http():
    with pytest.raises(auth.MissingUserTokenError):
        auth.user_token()
