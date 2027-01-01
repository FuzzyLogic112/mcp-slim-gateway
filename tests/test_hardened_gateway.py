"""Defensive regressions using only temporary configuration and fabricated MCP cards."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp_slim_gateway.catalog import ToolCatalog
from mcp_slim_gateway.config import DownstreamServerConfig, SecurityConfig, GatewayConfig, import_from_client, load_config, save_config
from mcp_slim_gateway.runtime import _build_stdio_params, index_configured_servers, _serialize_tool_obj
from mcp_slim_gateway.security import check_tool_policy, sanitize_output_value
from mcp_slim_gateway.tokens import estimate_tool_schema_tokens

FIXTURE = Path(__file__).resolve().parents[1] / "examples" / "paginated_cards_fixture.py"


def server(name, mode="normal", state="-"):
    return DownstreamServerConfig(command=sys.executable, args=[str(FIXTURE), mode, name, str(state)], read_only=True,
                                  allowed_tools=["list_blue", "list_green", "eu.list_blue"])


def cli(*args):
    return subprocess.run([sys.executable, "-m", "mcp_slim_gateway", *map(str, args)], text=True,
                          capture_output=True, timeout=45)


def payload(response):
    val = getattr(response, "structuredContent", None) or getattr(response, "structured_content", None)
    return val if isinstance(val, dict) else json.loads(response.content[0].text)


def test_codex_preserves_filters_and_disables_unsupported(tmp_path):
    src = tmp_path / "config.toml"
    dst = tmp_path / "gateway.json"
    src.write_text("""[mcp_servers.cards]
command="synthetic-never-executed"
enabled=false
enabled_tools=["list_blue"]
disabled_tools=["list_green"]
env_vars=["TEST_LOCAL_MCP_VAR"]
[mcp_servers.empty]
command="synthetic-never-executed"
enabled_tools=[]
[mcp_servers.review]
command="synthetic-never-executed"
default_tools_approval_mode="prompt"
""")
    result = import_from_client("codex", source_path=src, config_path=dst)
    cfg, _ = load_config(dst)
    assert cfg.servers["cards"].enabled is False
    assert cfg.servers["cards"].allowed_tools == ["list_blue"]
    assert cfg.servers["cards"].blocked_tools == ["list_green"]
    assert cfg.servers["cards"].env_vars == ["TEST_LOCAL_MCP_VAR"]
    assert cfg.servers["empty"].allowed_tools == []
    assert "review" not in cfg.servers and len(result["skipped"]) == 1
    if os.name != "nt":
        assert dst.stat().st_mode & 0o077 == 0


def test_minimal_env(monkeypatch):
    monkeypatch.setenv("TEST_SYNTHETIC_PARENT_ONLY", "TEST_ONLY_NOT_A_SECRET")
    monkeypatch.setenv("TEST_SYNTHETIC_FORWARDED", "local")
    cfg = DownstreamServerConfig(command=sys.executable, env={"OWN": "value"}, env_vars=["TEST_SYNTHETIC_FORWARDED"])
    env = _build_stdio_params(cfg).env
    assert "TEST_SYNTHETIC_PARENT_ONLY" not in env
    assert env["TEST_SYNTHETIC_FORWARDED"] == "local" and env["OWN"] == "value"


def test_explicit_read_only_and_deny():
    cfg = DownstreamServerConfig(command="fixture", read_only=True, allowed_tools=["read_item", "list_card", "get_card"])
    for hint in ({}, None, {"readOnlyHint": True, "destructiveHint": True}, {"readOnlyHint": False}, {"readOnlyHint": "true"}):
        assert not check_tool_policy("lab", "read_item", hint, cfg, SecurityConfig()).allowed
    assert not check_tool_policy("lab", "unreviewed", {"readOnlyHint": True}, cfg, SecurityConfig()).allowed
    assert check_tool_policy("lab", "read_item", {"readOnlyHint": True}, cfg, SecurityConfig()).allowed
    cfg.blocked_tools = ["read_item"]
    assert not check_tool_policy("lab", "read_item", {"readOnlyHint": True}, cfg, SecurityConfig()).allowed


def test_structure_and_aggregate_budget():
    value = {"password": "TEST_ONLY_DUMMY_VALUE", "nested": [{"Authorization": "DEMO_ONLY"}]}
    value["json"] = json.dumps(value)
    out, found, truncated = sanitize_output_value(value, redact=True, max_chars=4096)
    assert "TEST_ONLY_DUMMY_VALUE" not in json.dumps(out) and "DEMO_ONLY" not in json.dumps(out)
    assert "STRUCTURED_CREDENTIAL" in found and not truncated
    out, _, hit = sanitize_output_value({"items": ["A"*30]*10}, redact=True, max_chars=128)
    assert hit and len(json.dumps(out)) <= 128
    md = {"inputSchema": {"type": "object", "properties": {"password": {"type": "string", "default": "TEST_ONLY_DUMMY_VALUE"}}}}
    out, _, hit = sanitize_output_value(md, redact=True, max_chars=4096, metadata=True)
    assert not hit and out["inputSchema"]["properties"]["password"]["type"] == "string"
    assert "TEST_ONLY_DUMMY_VALUE" not in json.dumps(out)


async def _real_roundtrip(tmp_path):
    cfg_path = tmp_path / "config.json"
    state = tmp_path / "card-state"
    state.write_text("First revision of mock reference card")
    cfg = GatewayConfig(servers={"lab": server("lab"), "lab.eu": server("lab.eu", state=state)}, idle_ttl_seconds=1.2)
    save_config(cfg, cfg_path)
    catalog = ToolCatalog(cfg.resolve_catalog_path(cfg_path))
    indexed = await index_configured_servers(cfg, catalog)
    assert indexed["failed_server_count"] == 0 and len(catalog.active_tools(cfg)) == 4
    p = StdioServerParameters(command=sys.executable, args=["-m","mcp_slim_gateway","serve","--config",str(cfg_path)])
    with (tmp_path/"gateway.stderr").open("w+") as err:
        async with stdio_client(p, errlog=err) as (r,w):
            async with ClientSession(r,w) as session:
                await session.initialize()
                tools = [_serialize_tool_obj(x) for x in (await session.list_tools()).tools]
                async def invoke(name,args):
                    return payload(await session.call_tool(name,args))
                status = await invoke("gateway_status",{})
                expected = [estimate_tool_schema_tokens(t["name"],t["description"],t["inputSchema"],t["annotations"]) for t in tools]
                assert status["token_savings"]["gateway_total_bytes"] == sum(b for b,t in expected)
                assert status["token_savings"]["gateway_total_tokens"] == sum(t for b,t in expected)
                search = await invoke("search_tools",{"query":"*"})
                assert len(search["matches"]) == 4
                bad = await invoke("call_tool",{"tool_id":"lab.eu.list_green","arguments":{"ref":123}})
                assert bad["status"] == "error"
                unknown = await invoke("call_tool",{"tool_id":"lab.unknown","arguments":{}})
                assert unknown["status"] == "error"
                assert (await invoke("gateway_status",{}))["pool"]["warm_servers"] == 0
                good = await invoke("call_tool",{"tool_id":"lab.eu.list_green","arguments":{"ref":"green"}})
                assert good["status"] == "ok", good
                assert good["result"]["structured_content"]["alias"] == "lab.eu"
                assert "TEST_ONLY_DUMMY_VALUE" not in json.dumps(good)
                state.write_text("Second revision of mock reference card")
                changed = await invoke("call_tool",{"tool_id":"lab.eu.list_green","arguments":{"ref":"green"}})
                assert changed["status"] == "error"
                await asyncio.sleep(1.6)
                for _ in range(20):
                    status = await invoke("gateway_status", {})
                    if not status["pool"]["warm_servers"]:
                        break
                    await asyncio.sleep(0.3)
                assert status["pool"]["warm_servers"] == 0
        err.seek(0)
        assert "TEST_ONLY_DUMMY_VALUE" not in err.read()
    # The parent also owns a catalog object; neither it nor the stdio gateway
    # may hold an open database handle after the context exits.
    renamed = catalog.db_path.with_name("catalog-verified-closed.db")
    catalog.db_path.rename(renamed)
    renamed.unlink()
    assert not renamed.exists()


def test_paginated_stdio_routing_metadata_schema_and_redaction(tmp_path):
    asyncio.run(_real_roundtrip(tmp_path))


def test_stale_index_and_cli_failures(tmp_path):
    cfg_path = tmp_path / "config.json"
    cfg = GatewayConfig(servers={"lab":server("lab"),"gone":server("gone")})
    save_config(cfg,cfg_path)
    catalog=ToolCatalog(cfg.resolve_catalog_path(cfg_path))
    assert asyncio.run(index_configured_servers(cfg,catalog))["failed_server_count"] == 0
    cfg.servers.pop("gone")
    cfg.servers["broken"]=DownstreamServerConfig(command="SYNTHETIC_NEVER_INSTALLED")
    save_config(cfg,cfg_path)
    proc=cli("index","--config",cfg_path)
    assert proc.returncode != 0
    result=json.loads(proc.stdout)
    assert result["failed_server_count"] == 1 and result["indexed_server_count"] == 1
    assert list(catalog.get_indexed_servers()) == ["lab"]
    assert json.loads(cli("audit","--format","json","--config",cfg_path).stdout)["summary"]["indexed_servers"] == 1
    assert cli("index","--server","unknown","--config",cfg_path).returncode != 0
    cfg.servers["lab"]=server("lab","repeat")
    assert not catalog.active_tools(cfg)
    result=asyncio.run(index_configured_servers(cfg,catalog,only_server="lab"))
    assert result["failed_server_count"] == 1
    assert not catalog.active_tools(cfg)


def test_ambiguous_catalog_ids_invalidate_both(tmp_path):
    cfg=GatewayConfig(servers={"lab":server("lab","collision"),"lab.eu":server("lab.eu","collision")})
    catalog=ToolCatalog(tmp_path/"cache.db")
    result=asyncio.run(index_configured_servers(cfg,catalog))
    assert result["failed_server_count"] == 1
    assert catalog.active_tools(cfg) == []


def test_connections_close_after_reads_writes_and_transactions(tmp_path, monkeypatch):
    """Assert closed handles on all OSes (rename/unlink alone cannot prove it on POSIX)."""
    actual_connect = sqlite3.connect
    handles = []

    def tracked_connect(*args, **kwargs):
        connection = actual_connect(*args, **kwargs)
        handles.append(connection)  # keep all references alive deliberately
        return connection

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)
    catalog = ToolCatalog(tmp_path / "close-check.db")
    catalog.replace_server_tools("sample", [{"name": "read_card"}])
    assert catalog.get_tool("sample.read_card")
    assert catalog.list_all_tools()
    catalog.get_indexed_servers()
    catalog.mark_stale("sample")
    with pytest.raises(sqlite3.IntegrityError):
        # Duplicate names inside a replacement fail atomically.
        catalog.replace_server_tools("sample", [{"name": "read_card"}, {"name": "read_card"}])
    assert catalog.get_tool("sample.read_card")
    catalog.remove_server("sample")
    assert len(handles) >= 8
    for connection in handles:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")
    moved = catalog.db_path.with_name("closed.db")
    catalog.db_path.rename(moved)
    moved.unlink()
