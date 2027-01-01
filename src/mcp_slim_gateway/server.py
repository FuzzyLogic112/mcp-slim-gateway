"""Local stdio MCP lazy-loading gateway server exposing 4 ultra-slim meta-tools."""

from __future__ import annotations

import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from mcp.types import ToolAnnotations
from pydantic import Field

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # pragma: no cover - compatibility with mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]

from .catalog import ToolCatalog
from .config import GatewayConfig, load_config
from .runtime import DownstreamPool
from .security import check_tool_policy, sanitize_output_value
from .tokens import build_token_audit_report

# Route all logs to stderr so stdio JSON-RPC stream on stdout stays 100% clean.
logging.basicConfig(
    level=logging.WARNING,
    stream=sys.stderr,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("mcp_slim_gateway.server")


def _annotations(title: str, *, read_only: bool, idempotent: bool) -> ToolAnnotations:
    return ToolAnnotations(
        title=title,
        readOnlyHint=read_only,
        destructiveHint=False,
        idempotentHint=idempotent,
        openWorldHint=False,
    )


def get_gateway_meta_tool_specs() -> list[dict[str, Any]]:
    """Return wire-equivalent definitions of the 4 gateway meta-tools for Token Audit calculations."""
    return [
        {
            "name": "search_tools",
            "description": "Search indexed downstream MCP tools by keyword (EN/ZH) without starting servers. Returns compact tool cards.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Keyword or intent (English or Chinese). Use '*' to browse."},
                    "server": {"type": ["string", "null"], "description": "Optional downstream server name filter."},
                    "limit": {"type": "integer", "default": 8, "minimum": 1, "maximum": 30},
                },
                "required": ["query"],
            },
        },
        {
            "name": "inspect_tool",
            "description": "Fetch the full JSON inputSchema, description, and policy status for one tool_id from local cache.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "tool_id": {"type": "string", "description": "Qualified tool ID '<server>.<tool>' from search_tools."},
                },
                "required": ["tool_id"],
            },
        },
        {
            "name": "call_tool",
            "description": "Lazily start the target downstream MCP server if sleeping, enforce policy, invoke the tool, and sanitize output.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "tool_id": {"type": "string", "description": "Qualified tool ID '<server>.<tool>'."},
                    "arguments": {"type": "object", "default": {}, "description": "Tool arguments matching inspect_tool schema."},
                },
                "required": ["tool_id"],
            },
        },
        {
            "name": "gateway_status",
            "description": "Return gateway health, warm vs sleeping downstream servers, idle TTLs, and optional Token savings audit.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "include_token_audit": {"type": "boolean", "default": False},
                },
            },
        },
    ]


def create_gateway_server(
    config: GatewayConfig,
    catalog_path: Path,
) -> tuple[MCPServer, DownstreamPool, ToolCatalog]:
    """Build the stdio MCPServer, DownstreamPool, and ToolCatalog."""
    catalog = ToolCatalog(catalog_path)
    pool = DownstreamPool(config)

    @asynccontextmanager
    async def _lifespan(_app: Any) -> AsyncIterator[dict[str, Any]]:
        try:
            yield {"pool": pool, "catalog": catalog, "config": config}
        finally:
            await pool.close_all()

    server = MCPServer(
        name="mcp_slim_gateway",
        instructions=(
            "Lazy-loading MCP gateway. Workflow: "
            "(1) Call search_tools to find relevant '<server>.<tool>' cards from local cache; "
            "(2) Call inspect_tool('<server>.<tool>') to read its exact inputSchema; "
            "(3) Call call_tool('<server>.<tool>', arguments) to lazily start that server and run the tool."
        ),
        lifespan=_lifespan,
    )

    @server.tool(
        name="search_tools",
        title="Search Downstream MCP Tools",
        annotations=_annotations("Search Downstream MCP Tools", read_only=True, idempotent=True),
    )
    def search_tools(
        query: Annotated[
            str,
            Field(description="Keyword or intent (supports English and Chinese). Use '*' to list top tools."),
        ],
        server: Annotated[
            str | None,
            Field(default=None, description="Optional downstream server alias filter."),
        ] = None,
        limit: Annotated[
            int,
            Field(default=8, ge=1, le=30, description="Maximum compact tool cards to return."),
        ] = 8,
    ) -> dict[str, Any]:
        """Search indexed downstream MCP tools by keyword (EN/ZH) without starting servers. Returns compact tool cards."""
        enabled = {name for name, scfg in config.servers.items() if scfg.enabled}
        all_indexed = catalog.list_all_tools()
        if not all_indexed:
            return {
                "query": query,
                "total_indexed_tools": 0,
                "matches": [],
                "hint": (
                    "Local tool catalog is empty. Run `mcp-slim index` once to populate the catalog "
                    "from configured downstream servers."
                ),
            }

        matches = catalog.search_tools(query, server=server, limit=limit, enabled_servers=enabled)
        pool_snap = {s["server"]: s["state"] for s in pool.status_snapshot()["servers"]}
        for m in matches:
            srv_cfg = config.servers.get(m["server"])
            m["server_state"] = pool_snap.get(m["server"], "sleeping")
            if srv_cfg is not None:
                ann = (catalog.get_tool(m["tool_id"]) or {}).get("annotations")
                decision = check_tool_policy(m["server"], m["name"], ann, srv_cfg, config.security)
                m["policy_allowed"] = decision.allowed
        return {
            "query": query,
            "server_filter": server,
            "total_indexed_tools": len(all_indexed),
            "match_count": len(matches),
            "matches": matches,
        }

    @server.tool(
        name="inspect_tool",
        title="Inspect Single Tool Schema",
        annotations=_annotations("Inspect Single Tool Schema", read_only=True, idempotent=True),
    )
    def inspect_tool(
        tool_id: Annotated[
            str,
            Field(min_length=3, description="Qualified tool ID '<server>.<tool>' returned by search_tools."),
        ],
    ) -> dict[str, Any]:
        """Fetch the full JSON inputSchema, description, and policy status for one tool_id from local cache."""
        record = catalog.get_tool(tool_id)
        if record is None:
            return {
                "found": False,
                "tool_id": tool_id,
                "error": f"Tool '{tool_id}' was not found in local catalog.",
                "hint": "Call search_tools first to discover valid '<server>.<tool>' IDs, or re-run `mcp-slim index`.",
            }

        srv_name = record["server"]
        srv_cfg = config.servers.get(srv_name)
        if srv_cfg is None:
            policy = {"allowed": False, "reason": f"Server '{srv_name}' is not in current gateway config."}
        else:
            decision = check_tool_policy(srv_name, record["name"], record["annotations"], srv_cfg, config.security)
            policy = {"allowed": decision.allowed, "reason": decision.reason}

        return {
            "found": True,
            "tool_id": record["tool_id"],
            "server": srv_name,
            "name": record["name"],
            "description": record["description"],
            "inputSchema": record["inputSchema"],
            "annotations": record["annotations"],
            "read_only": record["read_only"],
            "estimated_tokens": record["estimated_tokens"],
            "policy": policy,
        }

    @server.tool(
        name="call_tool",
        title="Lazily Invoke Downstream MCP Tool",
        annotations=_annotations("Lazily Invoke Downstream MCP Tool", read_only=False, idempotent=False),
    )
    async def call_tool(
        tool_id: Annotated[
            str,
            Field(min_length=3, description="Qualified tool ID '<server>.<tool>' to execute."),
        ],
        arguments: Annotated[
            dict[str, Any] | None,
            Field(description="Optional JSON object of tool arguments matching the inspect_tool inputSchema."),
        ] = None,
    ) -> dict[str, Any]:
        """Lazily start the target downstream MCP server if sleeping, enforce policy, invoke the tool, and sanitize output."""
        if "." not in tool_id:
            return {
                "status": "error",
                "tool_id": tool_id,
                "error": "tool_id must use qualified '<server>.<tool>' format (e.g., 'github.list_issues').",
            }
        server_name, tool_name = tool_id.split(".", 1)
        srv_cfg = config.servers.get(server_name)
        if srv_cfg is None:
            return {
                "status": "error",
                "tool_id": tool_id,
                "error": f"Downstream server '{server_name}' is not configured.",
                "available_servers": sorted(config.servers.keys()),
            }

        catalog_entry = catalog.get_tool(tool_id)
        annotations = catalog_entry["annotations"] if catalog_entry else None
        decision = check_tool_policy(server_name, tool_name, annotations, srv_cfg, config.security)
        if not decision.allowed:
            return {
                "status": "blocked_by_policy",
                "tool_id": tool_id,
                "server": server_name,
                "reason": decision.reason,
            }

        try:
            raw_res = await pool.call_tool(server_name, tool_name, dict(arguments or {}))
        except Exception as exc:
            return {
                "status": "error",
                "tool_id": tool_id,
                "server": server_name,
                "error": str(exc),
            }

        sanitized, redacted_types, truncated = sanitize_output_value(
            raw_res,
            redact=config.security.redact_secrets,
            max_chars=config.security.max_output_chars,
        )
        return {
            "status": "error" if sanitized.get("is_error") else "ok",
            "tool_id": tool_id,
            "server": server_name,
            "result": sanitized,
            "security": {
                "redacted_secret_types": redacted_types,
                "output_truncated": truncated,
            },
        }

    @server.tool(
        name="gateway_status",
        title="Gateway Status & Token Savings",
        annotations=_annotations("Gateway Status & Token Savings", read_only=True, idempotent=True),
    )
    def gateway_status(
        include_token_audit: Annotated[
            bool,
            Field(default=False, description="When True, include per-server and heaviest-tool token audit breakdown."),
        ] = False,
    ) -> dict[str, Any]:
        """Return gateway health, warm vs sleeping downstream servers, idle TTLs, and optional Token savings audit."""
        snap = pool.status_snapshot()
        all_tools = catalog.list_all_tools()
        audit = build_token_audit_report(all_tools, get_gateway_meta_tool_specs())
        response: dict[str, Any] = {
            "pool": snap,
            "token_savings": audit["summary"],
            "security": {
                "global_read_only": config.security.global_read_only,
                "redact_secrets": config.security.redact_secrets,
                "max_output_chars": config.security.max_output_chars,
            },
        }
        if include_token_audit:
            response["token_audit"] = {
                "servers": audit["servers"],
                "heaviest_tools": audit["heaviest_tools"],
            }
        return response

    return server, pool, catalog


def run_stdio_server(
    config_path: Path | str | None = None,
    *,
    idle_ttl_override: float | None = None,
    force_read_only: bool = False,
) -> None:
    """Load config and start the stdio MCP gateway server."""
    cfg, resolved_cfg_path = load_config(config_path)
    if idle_ttl_override is not None:
        cfg.idle_ttl_seconds = idle_ttl_override
    if force_read_only:
        cfg.security.global_read_only = True
    catalog_path = cfg.resolve_catalog_path(resolved_cfg_path)
    server, _pool, _catalog = create_gateway_server(cfg, catalog_path)
    server.run(transport="stdio")
