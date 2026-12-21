"""Input validation and hard limits for the read-only tools."""

from __future__ import annotations

import re

from fastmcp.exceptions import ToolError

MAX_LIST = 200
MAX_ROWS = 100
DEFAULT_ROWS = 20

# system.* exposes other users' activity (audit, billing, query history...).
BLOCKED_CATALOGS = frozenset({"system"})


class GuardError(ToolError):
    """Input rejected by this server's own policy (before any Databricks call)."""


# Letters, digits, underscore, hyphen. No backticks, dots, spaces or quotes,
# so a validated part can be safely wrapped in backticks.
_PART = re.compile(r"^[A-Za-z0-9_-]{1,255}$")


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(int(value), high))


def check_part(value: str, kind: str) -> str:
    if not isinstance(value, str) or not _PART.match(value):
        raise GuardError(
            f"Invalid {kind} name {value!r}: use letters, digits, '_' or '-' only."
        )
    return value


def check_catalog(catalog: str) -> str:
    check_part(catalog, "catalog")
    if catalog.lower() in BLOCKED_CATALOGS:
        raise GuardError(f"The '{catalog}' catalog is not exposed by this server.")
    return catalog


def parse_full_name(full_name: str) -> tuple[str, str, str]:
    """Validate `catalog.schema.table` and return its three parts."""
    parts = full_name.split(".") if isinstance(full_name, str) else []
    if len(parts) != 3:
        raise GuardError("full_name must be catalog.schema.table")
    catalog, schema, table = parts
    return check_catalog(catalog), check_part(schema, "schema"), check_part(table, "table")


def quote_full_name(parts: tuple[str, str, str]) -> str:
    return ".".join(f"`{p}`" for p in parts)
