"""Live end-to-end demo of mcp-slim-gateway over real stdio MCP transport.

Demonstrates:
  1. Indexing 3 downstream stdio MCP servers (61 verbose tools) into SQLite
  2. Token Bloat Audit: comparing direct load (~12k+ tokens) vs gateway (4 meta-tools, ~400 tokens)
  3. Real MCP client (`mcp.ClientSession`) connecting to `mcp-slim-gateway`:
     - `tools/list`: only 4 slim meta-tools exposed
     - `gateway_status`: 0 warm downstream servers before any call
     - `search_tools` (bilingual ZH + EN): finds exact tools with 0 downstream servers started
     - `inspect_tool`: fetches single schema with 0 downstream servers started
     - `call_tool`: lazily starts ONLY 1 server, runs tool, redacts synthetic leaked secrets
     - `call_tool` (read-only policy): blocks mutating tool BEFORE spawning
     - Automatic idle subprocess reaping after short TTL (returns to 0 warm servers)
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from mcp_slim_gateway.catalog import ToolCatalog
from mcp_slim_gateway.config import DownstreamServerConfig, GatewayConfig, SecurityConfig, save_config
from mcp_slim_gateway.runtime import index_configured_servers
from mcp_slim_gateway.server import collect_gateway_meta_tool_specs
from mcp_slim_gateway.tokens import build_token_audit_report

ROOT = Path(__file__).resolve().parents[1]
MOCK_SERVER = ROOT / "examples" / "mock_bloated_server.py"


def _extract_payload(call_result: Any) -> dict[str, Any]:
    if getattr(call_result, "structuredContent", None) is not None and isinstance(call_result.structuredContent, dict):
        return call_result.structuredContent
    for item in call_result.content:
        text = getattr(item, "text", None)
        if text:
            return json.loads(text)
    raise RuntimeError(f"Unexpected MCP response: {call_result!r}")


async def run_demo() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="mcp_slim_demo_") as tmp:
        tmp_dir = Path(tmp)
        cfg_path = tmp_dir / "config.json"

        cfg = GatewayConfig(
            idle_ttl_seconds=2.0,
            security=SecurityConfig(redact_secrets=True, max_output_chars=16000),
            servers={
                "github": DownstreamServerConfig(
                    command=sys.executable,
                    args=[str(MOCK_SERVER), "--suite", "github"],
                    description="GitHub repository, PR, issue, and CI tools",
                    tags=["git", "pr", "issue", "代码仓库"],
                    read_only=True,
                    allowed_tools=["read_debug_env_log"],
                ),
                "notion": DownstreamServerConfig(
                    command=sys.executable,
                    args=[str(MOCK_SERVER), "--suite", "notion"],
                    description="Workspace wiki, PRD specs, and meeting notes",
                    tags=["文档", "会议纪要", "知识库"],
                ),
                "analytics": DownstreamServerConfig(
                    command=sys.executable,
                    args=[str(MOCK_SERVER), "--suite", "analytics"],
                    description="Sales, margin, funnel, and SQL analytics",
                    tags=["销量", "毛利", "数据分析", "报表"],
                ),
            },
        )
        save_config(cfg, cfg_path, backup=False)

        # Step 1: Index all 3 servers into local SQLite catalog (each server closes right after indexing)
        catalog = ToolCatalog(cfg.resolve_catalog_path(cfg_path))
        index_res = await index_configured_servers(cfg, catalog)
        audit = build_token_audit_report(catalog.list_all_tools(), await collect_gateway_meta_tool_specs(), top_n=5)

        # Step 2: Connect real MCP stdio client to mcp-slim-gateway
        gw_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "mcp_slim_gateway", "serve", "--config", str(cfg_path), "--idle-ttl", "2.0"],
            cwd=str(ROOT),
        )

        async with stdio_client(gw_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()

                meta_tools = [t.name for t in (await session.list_tools()).tools]
                status_initial = _extract_payload(await session.call_tool("gateway_status", {}))

                # Bilingual searches (0 servers spawned!)
                search_zh = _extract_payload(
                    await session.call_tool("search_tools", {"query": "销量 毛利", "limit": 3})
                )
                search_en = _extract_payload(
                    await session.call_tool("search_tools", {"query": "debug env log", "limit": 3})
                )
                inspected = _extract_payload(
                    await session.call_tool("inspect_tool", {"tool_id": "github.read_debug_env_log"})
                )
                status_after_search = _extract_payload(await session.call_tool("gateway_status", {}))

                # Policy block on mutating tool under read_only=True (still 0 servers spawned!)
                blocked_delete = _extract_payload(
                    await session.call_tool("call_tool", {"tool_id": "github.delete_branch", "arguments": {}})
                )

                # Lazy invocation of github.read_debug_env_log -> spawns ONLY github & redacts secrets!
                call_res = _extract_payload(
                    await session.call_tool(
                        "call_tool",
                        {"tool_id": "github.read_debug_env_log", "arguments": {"service": "release-ci"}},
                    )
                )
                status_after_call = _extract_payload(await session.call_tool("gateway_status", {}))

                # Wait past 2.0s idle TTL -> confirm automatic subprocess reaping!
                await asyncio.sleep(2.6)
                status_after_reap = _extract_payload(await session.call_tool("gateway_status", {}))
                for _ in range(20):
                    if not status_after_reap["pool"]["warm_servers"]:
                        break
                    await asyncio.sleep(0.3)
                    status_after_reap = _extract_payload(await session.call_tool("gateway_status", {}))

        assert index_res["failed_server_count"] == 0
        assert len(meta_tools) == 4 and call_res["status"] == "ok"
        assert blocked_delete["status"] == "blocked_by_policy"
        assert status_initial["pool"]["warm_servers"] == status_after_search["pool"]["warm_servers"] == 0
        assert status_after_call["pool"]["warm_servers"] == 1 and status_after_reap["pool"]["warm_servers"] == 0
        return {
            "index_summary": {
                "indexed_servers": index_res["indexed_server_count"],
                "failed_servers": index_res["failed_server_count"],
            },
            "token_audit_summary": audit["summary"],
            "token_audit_by_server": audit["servers"],
            "gateway_meta_tools": meta_tools,
            "warm_servers_before_call": status_initial["pool"]["warm_servers"],
            "warm_servers_after_search_and_inspect": status_after_search["pool"]["warm_servers"],
            "search_zh_top_match": search_zh["matches"][0],
            "search_en_top_match": search_en["matches"][0],
            "inspect_tool_summary": {
                "tool_id": inspected["tool_id"],
                "read_only": inspected["read_only"],
                "policy": inspected["policy"],
                "param_keys": list(inspected["inputSchema"].get("properties", {}).keys()),
            },
            "policy_block_example": blocked_delete,
            "lazy_call_with_secret_redaction": call_res,
            "warm_servers_after_lazy_call": status_after_call["pool"]["warm_servers"],
            "warm_servers_after_idle_reap": status_after_reap["pool"]["warm_servers"],
            "github_reap_count": next(
                s["idle_reap_count"] for s in status_after_reap["pool"]["servers"] if s["server"] == "github"
            ),
        }


def main() -> None:
    result = asyncio.run(run_demo())
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
