"""Local stdio MCP lazy-loading gateway server exposing 4 ultra-slim meta-tools."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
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
from .runtime import DownstreamPool, CatalogChanged, MetadataChanged, QueueTimeout, UnknownOutcome, _serialize_tool_obj, valid_arguments
from .schema_pages import schema_page
from .security import check_tool_policy, sanitize_output_value, _is_secret_field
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


async def collect_gateway_meta_tool_specs(server: MCPServer | None = None) -> list[dict[str, Any]]:
    """Read the SDK's actual registered tools (same fields as downstream indexing)."""
    if server is not None:
        return [_serialize_tool_obj(tool) for tool in await server.list_tools()]
    with tempfile.TemporaryDirectory() as d:
        gateway, _, _ = create_gateway_server(GatewayConfig(), Path(d) / "catalog.db")
        return [_serialize_tool_obj(tool) for tool in await gateway.list_tools()]


def get_gateway_meta_tool_specs() -> list[dict[str, Any]]:
    """Synchronous helper for CLI and non-async callers, using the registered definitions."""
    return asyncio.run(collect_gateway_meta_tool_specs())


def create_gateway_server(
    config: GatewayConfig,
    catalog_path: Path,
) -> tuple[MCPServer, DownstreamPool, ToolCatalog]:
    """Build the stdio MCPServer, DownstreamPool, and ToolCatalog."""
    catalog = ToolCatalog(catalog_path)
    pool = DownstreamPool(config)
    configured_secrets = tuple(sorted({
        value for srv in config.servers.values()
        for key, value in {**{k: os.environ.get(k, "") for k in srv.env_vars}, **srv.env}.items()
        if _is_secret_field(key) and value
    }, key=len, reverse=True))

    def safe(value: dict[str, Any], *, metadata: bool = False) -> dict[str, Any]:
        clean, types, truncated = sanitize_output_value(value, redact=config.security.redact_secrets,
                                                        max_chars=config.security.max_output_chars, metadata=metadata, known_secrets=configured_secrets)
        return clean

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
        enabled = catalog.active_servers(config)
        all_indexed = catalog.active_tools(config)
        if not all_indexed:
            return safe({
                "query": query,
                "total_indexed_tools": 0,
                "matches": [],
                "hint": (
                    "Local tool catalog is empty. Run `mcp-slim index` once to populate the catalog "
                    "from configured downstream servers."
                ),
            }, metadata=True)

        matches = catalog.search_tools(query, server=server, limit=limit, enabled_servers=enabled)
        pool_snap = {s["server"]: s["state"] for s in pool.status_snapshot()["servers"]}
        for m in matches:
            srv_cfg = config.servers.get(m["server"])
            m["server_state"] = pool_snap.get(m["server"], "sleeping")
            if srv_cfg is not None:
                ann = (catalog.get_tool(m["tool_id"]) or {}).get("annotations")
                decision = check_tool_policy(m["server"], m["name"], ann, srv_cfg, config.security)
                m["policy_allowed"] = decision.allowed and not m["stale"]
                if m["stale"]:
                    m["hint"] = "Re-index this tool: mcp-slim index"
        return safe({
            "query": query,
            "server_filter": server,
            "total_indexed_tools": len(all_indexed),
            "match_count": len(matches),
            "matches": matches,
        }, metadata=True)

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
        schema_offset: Annotated[int, Field(ge=0, description="Character offset in the redacted schema.")] = 0,
        schema_max_chars: Annotated[int | None, Field(ge=1, description="Optional maximum characters per chunk.")] = None,
    ) -> dict[str, Any]:
        """Fetch the full JSON inputSchema, description, and policy status for one tool_id from local cache."""
        record = catalog.get_tool(tool_id)
        if record is None or record["server"] not in catalog.active_servers(config):
            return safe({
                "found": False,
                "tool_id": tool_id,
                "error": f"Tool '{tool_id}' was not found in local catalog.",
                "hint": "Call search_tools first to discover valid '<server>.<tool>' IDs, or re-run `mcp-slim index`.",
            }, metadata=True)

        srv_name = record["server"]
        srv_cfg = config.servers.get(srv_name)
        if srv_cfg is None:
            policy = {"allowed": False, "reason": f"Server '{srv_name}' is not in current gateway config."}
        else:
            decision = check_tool_policy(srv_name, record["name"], record["annotations"], srv_cfg, config.security)
            policy = {"allowed": decision.allowed, "reason": decision.reason}

        if record["stale"]:
            policy = {"allowed": False, "reason": "Re-index this tool: mcp-slim index"}
        # Sanitize the entire document once, before slicing; a boundary may split a secret.
        # Metadata always uses redaction, independent of downstream output preferences.
        clean_record, _, _ = sanitize_output_value({
            "found": True,
            "stale": record["stale"],
            **({"hint": "Re-index this tool: mcp-slim index"} if record["stale"] else {}),
            "tool_id": record["tool_id"],
            "server": srv_name,
            "name": record["name"],
            "description": record["description"],
            "inputSchema": record["inputSchema"],
            "annotations": record["annotations"],
            "read_only": record["read_only"],
            "estimated_tokens": record["estimated_tokens"],
            "policy": policy,
        }, redact=True, known_secrets=configured_secrets, max_chars=None, metadata=True)
        return schema_page(clean_record, schema_offset, schema_max_chars, config.security.max_output_chars)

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
        entry = catalog.get_tool(tool_id)
        if entry is None or entry["server"] not in catalog.active_servers(config):
            return safe({"status": "error", "tool_id": tool_id,
                         "error": "Unknown or stale tool; run mcp-slim index and review"})
        if entry["stale"]:
            return safe({"status": "error", "stale": True, "hint": "Re-index this tool: mcp-slim index"})
        server_name, tool_name = entry["server"], entry["name"]
        srv_cfg = config.servers[server_name]
        annotations = entry["annotations"]
        decision = check_tool_policy(server_name, tool_name, annotations, srv_cfg, config.security)
        if not decision.allowed:
            return safe({
                "status": "blocked_by_policy",
                "tool_id": tool_id,
                "server": server_name,
                "reason": decision.reason,
            })

        if not valid_arguments(entry["inputSchema"], arguments or {}):
            return safe({"status": "error", "tool_id": tool_id, "error": "Arguments do not satisfy the indexed inputSchema"})
        def verify_catalog() -> None:
            status = catalog.call_admission_status(entry, config)
            if status != "current":
                raise CatalogChanged(status)

        try:
            raw_res = await pool.call_tool(server_name, tool_name, dict(arguments or {}), entry, verify_catalog)
        except CatalogChanged as exc:
            return safe({"status": "error", "stale": exc.stale,
                         "hint": "Catalog changed; inspect current tool or re-index: mcp-slim index"})
        except MetadataChanged:
            catalog.mark_tool_stale(tool_id, entry["indexed_at"])
            return safe({"status": "error", "stale": True, "hint": "Downstream definition changed; re-index: mcp-slim index"})
        except QueueTimeout:
            return safe({"status": "queue_timeout", "hint": "Queue deadline expired before dispatch."})
        except UnknownOutcome:
            return safe({"status": "unknown_outcome", "hint": "操作可能已在下游执行，请核实后再重试"})
        except Exception as exc:
            return safe({
                "status": "error",
                "tool_id": tool_id,
                "server": server_name,
                "error": f"{type(exc).__name__}: downstream call failed; review server or re-index",
            })

        sanitized, redacted_types, truncated = sanitize_output_value(
            raw_res,
            redact=config.security.redact_secrets,
            max_chars=config.security.max_output_chars,
            known_secrets=configured_secrets,
        )
        return safe({
            "status": "error" if raw_res.get("is_error") else ("truncated" if truncated else "ok"),
            "tool_id": tool_id,
            "server": server_name,
            "result": sanitized,
            "security": {
                "redacted_secret_types": redacted_types,
                "output_truncated": truncated,
            },
        })

    @server.tool(
        name="gateway_status",
        title="Gateway Status & Token Savings",
        annotations=_annotations("Gateway Status & Token Savings", read_only=True, idempotent=True),
    )
    async def gateway_status(
        include_token_audit: Annotated[
            bool,
            Field(default=False, description="When True, include per-server and heaviest-tool token audit breakdown."),
        ] = False,
    ) -> dict[str, Any]:
        """Return gateway health, warm vs sleeping downstream servers, idle TTLs, and optional Token savings audit."""
        snap = pool.status_snapshot()
        all_tools = catalog.active_tools(config)
        audit = build_token_audit_report(all_tools, await collect_gateway_meta_tool_specs(server))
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
        return safe(response, metadata=True)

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
        if idle_ttl_override <= 0:
            raise ValueError("idle TTL must be positive")
        cfg.idle_ttl_seconds = idle_ttl_override
    if force_read_only:
        cfg.security.global_read_only = True
    catalog_path = cfg.resolve_catalog_path(resolved_cfg_path)
    server, _pool, _catalog = create_gateway_server(cfg, catalog_path)
    server.run(transport="stdio")
