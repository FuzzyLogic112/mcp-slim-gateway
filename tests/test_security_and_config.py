"""Unit tests for policy enforcement, secret redaction, truncation, and multi-client config import."""

from __future__ import annotations

import json
from pathlib import Path

from mcp_slim_gateway.config import (
    DownstreamServerConfig,
    SecurityConfig,
    import_from_client,
    load_config,
    render_client_snippet,
)
from mcp_slim_gateway.security import check_tool_policy, sanitize_output_value


def test_read_only_and_allow_deny_policies() -> None:
    srv_ro = DownstreamServerConfig(command="python", args=["-m", "demo"], read_only=True, allowed_tools=["list_items","get_record","delete_branch"])
    sec_default = SecurityConfig()

    assert check_tool_policy("demo", "list_items", {"readOnlyHint": True}, srv_ro, sec_default).allowed is True
    denied = check_tool_policy("demo", "delete_branch", {"readOnlyHint": False}, srv_ro, sec_default)
    assert denied.allowed is False
    assert "read-only" in (denied.reason or "")

    # Unknown read-only hints fail closed
    assert check_tool_policy("demo", "update_record", None, srv_ro, sec_default).allowed is False
    assert check_tool_policy("demo", "get_record", None, srv_ro, sec_default).allowed is False

    # Allow / block lists
    srv_filtered = DownstreamServerConfig(
        command="python",
        args=["-m", "demo"],
        allowed_tools=["list_items", "get_item"],
        blocked_tools=["get_item"],
    )
    assert check_tool_policy("demo", "list_items", None, srv_filtered, sec_default).allowed is True
    assert check_tool_policy("demo", "get_item", None, srv_filtered, sec_default).allowed is False
    assert check_tool_policy("demo", "other_tool", None, srv_filtered, sec_default).allowed is False


def test_secret_redaction_and_output_truncation() -> None:
    fake_gh = "ghp_" + "A1B2C3D4E5F6G7H8I9J0K1L2"
    fake_sk = "sk-proj-" + "TestSecretValue1234567890"
    fake_aws = "AKIA" + "0123456789ABCDEF"
    payload = {
        "content": [
            {"type": "text", "text": f"gh={fake_gh} openai={fake_sk} aws={fake_aws} password=SuperSecretPassword99"},
            {"type": "text", "text": "X" * 60},
        ]
    }
    sanitized, types, truncated = sanitize_output_value(payload, redact=True, max_chars=1000)
    first_text = sanitized["content"][0]["text"]
    assert fake_gh not in first_text
    assert fake_sk not in first_text
    assert fake_aws not in first_text
    assert "SuperSecretPassword99" not in first_text
    assert "GITHUB_TOKEN" in types
    assert "OPENAI_OR_SK_KEY" in types
    assert "AWS_ACCESS_KEY" in types
    assert "CREDENTIAL_ASSIGNMENT" in types
    assert truncated is False
    limited, _, hit = sanitize_output_value(payload, redact=True, max_chars=128)
    assert hit is True
    assert limited["output_truncated"] is True
    assert len(json.dumps(limited)) <= 128


def test_import_from_gemini_json_and_codex_toml_skips_self_and_http(tmp_path: Path) -> None:
    gw_cfg_path = tmp_path / "gateway.json"

    gemini_file = tmp_path / "settings.json"
    gemini_file.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "pptx-chart-audit": {"command": "python", "args": ["-m", "pptx_chart_audit_mcp"]},
                    "mcp-slim-gateway": {"command": "python", "args": ["-m", "mcp_slim_gateway"]},
                    "remote-http": {"url": "https://example.invalid/mcp"},
                }
            }
        ),
        encoding="utf-8",
    )
    res_g = import_from_client("gemini", source_path=gemini_file, config_path=gw_cfg_path)
    assert res_g["imported"] == ["pptx-chart-audit"]
    assert len(res_g["skipped"]) == 2

    codex_file = tmp_path / "config.toml"
    codex_file.write_text(
        '[mcp_servers.sqlite_local]\ncommand = "python"\nargs = ["-m", "sqlite_mcp"]\n'
        '[mcp_servers.mcp_slim_gateway]\ncommand = "python"\nargs = ["-m", "mcp_slim_gateway", "serve"]\n',
        encoding="utf-8",
    )
    res_c = import_from_client("codex", source_path=codex_file, config_path=gw_cfg_path)
    assert res_c["imported"] == ["sqlite_local"]

    cfg, _ = load_config(gw_cfg_path)
    assert set(cfg.servers.keys()) == {"pptx-chart-audit", "sqlite_local"}

    # Snippets format check
    gemini_snip = render_client_snippet("gemini", config_path=gw_cfg_path)
    assert '"mcp-slim-gateway"' in gemini_snip
    codex_snip = render_client_snippet("codex", config_path=gw_cfg_path)
    assert "[mcp_servers.mcp_slim_gateway]" in codex_snip
