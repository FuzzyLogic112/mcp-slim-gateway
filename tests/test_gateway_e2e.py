"""Real subprocess end-to-end tests using mcp.ClientSession + stdio_client."""

from __future__ import annotations

import asyncio
import json
import sys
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
    raise AssertionError(f"Could not extract JSON payload from MCP result: {call_result!r}")


async def _run_full_e2e(tmp_dir: Path) -> None:
    cfg_path = tmp_dir / "config.json"
    cfg = GatewayConfig(
        idle_ttl_seconds=1.8,
        security=SecurityConfig(redact_secrets=True, max_output_chars=8000),
        servers={
            "github": DownstreamServerConfig(
                command=sys.executable,
                args=[str(MOCK_SERVER), "--suite", "github"],
                description="GitHub repository tools",
                tags=["git", "pr"],
                read_only=True,
                    allowed_tools=["read_debug_env_log"],
            ),
            "notion": DownstreamServerConfig(
                command=sys.executable,
                args=[str(MOCK_SERVER), "--suite", "notion"],
                description="Notion workspace wiki and meeting notes",
                tags=["文档", "会议纪要"],
            ),
            "analytics": DownstreamServerConfig(
                command=sys.executable,
                args=[str(MOCK_SERVER), "--suite", "analytics"],
                description="Sales and margin SQL analytics",
                tags=["销量", "毛利"],
            ),
        },
    )
    save_config(cfg, cfg_path, backup=False)

    # 1. Index 3 bloated downstream servers (61 tools total)
    catalog = ToolCatalog(cfg.resolve_catalog_path(cfg_path))
    idx_res = await index_configured_servers(cfg, catalog)
    assert idx_res["indexed_server_count"] == 3
    assert idx_res["failed_server_count"] == 0

    audit = build_token_audit_report(catalog.list_all_tools(), await collect_gateway_meta_tool_specs())
    assert audit["summary"]["indexed_tools"] == 61
    assert audit["summary"]["saved_pct"] >= 90.0

    # 2. Spawn real mcp-slim-gateway subprocess over stdio
    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcp_slim_gateway", "serve", "--config", str(cfg_path), "--idle-ttl", "1.8"],
    )

    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            # Only 4 ultra-slim meta-tools exposed
            tools_list = [t.name for t in (await session.list_tools()).tools]
            assert tools_list == ["search_tools", "inspect_tool", "call_tool", "gateway_status"]

            # 0 warm servers initially
            st0 = _extract_payload(await session.call_tool("gateway_status", {"include_token_audit": True}))
            assert st0["pool"]["warm_servers"] == 0
            assert st0["token_savings"]["saved_pct"] >= 90.0

            # Bilingual search does NOT spawn any downstream process
            zh_search = _extract_payload(await session.call_tool("search_tools", {"query": "会议纪要", "limit": 5}))
            assert any(m["server"] == "notion" for m in zh_search["matches"])

            en_search = _extract_payload(await session.call_tool("search_tools", {"query": "debug env log", "limit": 5}))
            assert en_search["matches"][0]["tool_id"] == "github.read_debug_env_log"

            inspected = _extract_payload(
                await session.call_tool("inspect_tool", {"tool_id": "github.read_debug_env_log"})
            )
            assert inspected["found"] is True
            assert inspected["policy"]["allowed"] is True

            st1 = _extract_payload(await session.call_tool("gateway_status", {}))
            assert st1["pool"]["warm_servers"] == 0

            # Mutating tool on read_only=True server is blocked BEFORE spawning
            blocked = _extract_payload(
                await session.call_tool("call_tool", {"tool_id": "github.delete_branch", "arguments": {}})
            )
            assert blocked["status"] == "blocked_by_policy"
            st_after_block = _extract_payload(await session.call_tool("gateway_status", {}))
            assert st_after_block["pool"]["warm_servers"] == 0

            # First allowed call lazily starts ONLY 'github' and redacts synthetic secrets
            called = _extract_payload(
                await session.call_tool(
                    "call_tool",
                    {"tool_id": "github.read_debug_env_log", "arguments": {"service": "ci"}},
                )
            )
            assert called["status"] == "ok"
            assert "GITHUB_TOKEN" in called["security"]["redacted_secret_types"]
            assert "OPENAI_OR_SK_KEY" in called["security"]["redacted_secret_types"]
            serialized_out = json.dumps(called["result"])
            assert "SyntheticDemoToken" not in serialized_out
            assert "SyntheticDemoKey" not in serialized_out
            assert "[REDACTED:GITHUB_TOKEN]" in serialized_out

            st2 = _extract_payload(await session.call_tool("gateway_status", {}))
            assert st2["pool"]["warm_servers"] == 1
            assert st2["pool"]["sleeping_servers"] == 2

            # Wait past idle TTL (1.8s) -> automatic reaping returns warm_servers to 0!
            await asyncio.sleep(2.4)
            st3 = _extract_payload(await session.call_tool("gateway_status", {}))
            for _ in range(20):
                if not st3["pool"]["warm_servers"]:
                    break
                await asyncio.sleep(0.3)
                st3 = _extract_payload(await session.call_tool("gateway_status", {}))
            assert st3["pool"]["warm_servers"] == 0
            gh_row = next(s for s in st3["pool"]["servers"] if s["server"] == "github")
            assert gh_row["idle_reap_count"] >= 1


def test_real_stdio_gateway_lazy_load_policy_redaction_and_idle_reap(tmp_path: Path) -> None:
    asyncio.run(_run_full_e2e(tmp_path))


def test_cli_workflow_init_import_index_audit_search(tmp_path: Path) -> None:
    """Verify the full user CLI workflow (init -> import -> index -> audit -> search -> install-snippet)."""
    import subprocess

    cfg_path = tmp_path / "gw.json"
    src_json = tmp_path / "gemini_settings.json"
    src_json.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "analytics": {
                        "command": sys.executable,
                        "args": [str(MOCK_SERVER), "--suite", "analytics"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    def run_cli(*args: str) -> str:
        proc = subprocess.run(
            [sys.executable, "-m", "mcp_slim_gateway", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        return proc.stdout

    assert "created" in run_cli("init", "--config", str(cfg_path))
    imp_out = json.loads(run_cli("import", "--from", "gemini", "--source", str(src_json), "--config", str(cfg_path)))
    assert imp_out["imported"] == ["analytics"]

    idx_out = json.loads(run_cli("index", "--config", str(cfg_path)))
    assert idx_out["indexed_server_count"] == 1
    assert idx_out["token_summary"]["indexed_tools"] == 20

    aud_out = json.loads(run_cli("audit", "--config", str(cfg_path), "--format", "json"))
    assert aud_out["summary"]["indexed_tools"] == 20
    assert aud_out["summary"]["saved_pct"] > 75.0

    srch_out = json.loads(run_cli("search", "销量", "--config", str(cfg_path)))
    assert srch_out["matches"][0]["tool_id"] == "analytics.query_sales_metrics"

    snip = run_cli("install-snippet", "--client", "codex", "--config", str(cfg_path))
    assert "[mcp_servers.mcp_slim_gateway]" in snip

