"""Unit tests for SQLite ToolCatalog, bilingual search ranking, and Token Bloat Audit."""

from __future__ import annotations

from pathlib import Path

from mcp_slim_gateway.catalog import ToolCatalog, tokenize_bilingual
from mcp_slim_gateway.server import get_gateway_meta_tool_specs
from mcp_slim_gateway.tokens import build_token_audit_report, format_token_audit_markdown


def test_bilingual_tokenizer_handles_camel_snake_and_cjk() -> None:
    toks_en = tokenize_bilingual("listPullRequests audit_chart_values")
    assert "list" in toks_en
    assert "pull" in toks_en
    assert "requests" in toks_en
    assert "audit" in toks_en
    assert "chart" in toks_en

    toks_zh = tokenize_bilingual("查询月度销量与图表差异")
    assert "销量" in toks_zh
    assert "图表" in toks_zh
    assert "差异" in toks_zh


def test_catalog_persistence_search_and_token_audit(tmp_path: Path) -> None:
    catalog = ToolCatalog(tmp_path / "catalog.db")
    catalog.replace_server_tools(
        "github",
        [
            {
                "name": "list_pull_requests",
                "description": "List open pull requests in a GitHub repo / 列出仓库 PR",
                "inputSchema": {
                    "type": "object",
                    "properties": {"repo": {"type": "string"}, "state": {"type": "string"}},
                    "required": ["repo"],
                },
                "annotations": {"readOnlyHint": True},
            },
            {
                "name": "delete_branch",
                "description": "Delete a remote git branch permanently.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"repo": {"type": "string"}, "branch": {"type": "string"}},
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": True},
            },
        ],
        server_description="GitHub source control",
        tags=["git", "pr"],
    )
    catalog.replace_server_tools(
        "office",
        [
            {
                "name": "audit_chart_values",
                "description": "核对 PPT 图表缓存、内嵌工作簿与外部 Excel 源表三方数值差异",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "pptx_path": {"type": "string"},
                        "xlsx_path": {"type": "string"},
                        "chart_id": {"type": "string"},
                    },
                },
                "annotations": {"readOnlyHint": True},
            }
        ],
        server_description="PowerPoint and Excel auditing",
        tags=["ppt", "excel", "图表"],
    )

    # English query
    en_hits = catalog.search_tools("pull request")
    assert en_hits and en_hits[0]["tool_id"] == "github.list_pull_requests"
    assert en_hits[0]["read_only"] is True

    # Chinese query
    zh_hits = catalog.search_tools("图表 差异")
    assert zh_hits and zh_hits[0]["tool_id"] == "office.audit_chart_values"

    # Server filter
    filtered = catalog.search_tools("*", server="github")
    assert {r["server"] for r in filtered} == {"github"}
    assert len(filtered) == 2

    # Token audit report & markdown formatting
    report = build_token_audit_report(catalog.list_all_tools(), get_gateway_meta_tool_specs())
    assert report["summary"]["indexed_servers"] == 2
    assert report["summary"]["indexed_tools"] == 3
    md = format_token_audit_markdown(report)
    assert "MCP Token Bloat Audit Report" in md
    assert "`github`" in md and "`office`" in md
