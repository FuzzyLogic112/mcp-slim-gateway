"""Deterministic offline token estimation and MCP Token Bloat Audit reporting."""

from __future__ import annotations

import json
import math
import re
from typing import Any

_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")


def estimate_text_tokens(text: str) -> int:
    """Estimate LLM token count offline with CJK-aware calibration.

    Calibrated conservatively against BPE tokenizers (cl100k_base / o200k_base):
    - CJK characters average ~1.15 tokens per character
    - ASCII / JSON syntax averages ~1 token per 3.8 characters
    """
    if not text:
        return 0
    cjk_chars = len(_CJK_RE.findall(text))
    other_chars = len(text) - cjk_chars
    est = math.ceil(cjk_chars * 1.15 + other_chars / 3.8)
    return max(1, est)


def estimate_tool_schema_tokens(
    name: str,
    description: str,
    input_schema: dict[str, Any] | None,
    annotations: dict[str, Any] | None = None,
) -> tuple[int, int]:
    """Return `(schema_bytes, estimated_tokens)` for a single MCP tool definition."""
    wire_obj: dict[str, Any] = {
        "name": name,
        "description": description or "",
        "inputSchema": input_schema or {"type": "object", "properties": {}},
    }
    if annotations:
        wire_obj["annotations"] = annotations
    serialized = json.dumps(wire_obj, ensure_ascii=False, separators=(",", ":"))
    byte_len = len(serialized.encode("utf-8"))
    # Add small per-tool framing overhead (~12 tokens for tool wrapper structure)
    tokens = estimate_text_tokens(serialized) + 12
    return byte_len, tokens


def build_token_audit_report(
    tools_rows: list[dict[str, Any]],
    gateway_meta_tools: list[dict[str, Any]],
    top_n: int = 10,
) -> dict[str, Any]:
    """Compute a complete Token Bloat Audit comparing direct MCP loading vs mcp-slim-gateway."""
    by_server: dict[str, dict[str, Any]] = {}
    direct_total_tokens = 0
    direct_total_bytes = 0

    for row in tools_rows:
        srv = row["server"]
        toks = int(row["estimated_tokens"])
        bsize = int(row["schema_bytes"])
        direct_total_tokens += toks
        direct_total_bytes += bsize
        entry = by_server.setdefault(
            srv,
            {
                "server": srv,
                "tool_count": 0,
                "schema_bytes": 0,
                "estimated_tokens": 0,
                "share_pct": 0.0,
            },
        )
        entry["tool_count"] += 1
        entry["schema_bytes"] += bsize
        entry["estimated_tokens"] += toks

    server_ranking = sorted(by_server.values(), key=lambda x: x["estimated_tokens"], reverse=True)
    for entry in server_ranking:
        entry["share_pct"] = (
            round(entry["estimated_tokens"] / direct_total_tokens * 100.0, 1)
            if direct_total_tokens > 0
            else 0.0
        )

    gateway_tokens = 0
    gateway_bytes = 0
    for mt in gateway_meta_tools:
        b, t = estimate_tool_schema_tokens(
            mt["name"],
            mt.get("description", ""),
            mt.get("inputSchema"),
            mt.get("annotations"),
        )
        gateway_bytes += b
        gateway_tokens += t

    saved_tokens = direct_total_tokens - gateway_tokens
    saved_pct = (
        round(saved_tokens / direct_total_tokens * 100.0, 1)
        if direct_total_tokens > 0
        else 0.0
    )

    heaviest_tools = sorted(
        tools_rows,
        key=lambda r: int(r["estimated_tokens"]),
        reverse=True,
    )[:top_n]

    return {
        "summary": {
            "indexed_servers": len(server_ranking),
            "indexed_tools": len(tools_rows),
            "direct_total_bytes": direct_total_bytes,
            "direct_total_tokens": direct_total_tokens,
            "gateway_meta_tool_count": len(gateway_meta_tools),
            "gateway_total_bytes": gateway_bytes,
            "gateway_total_tokens": gateway_tokens,
            "saved_tokens_per_turn": saved_tokens,
            "estimation_scope": "Tool definitions only; offline estimator, not actual model billing or later tool calls",
            "saved_pct": saved_pct,
        },
        "servers": server_ranking,
        "heaviest_tools": [
            {
                "tool_id": r["tool_id"],
                "server": r["server"],
                "estimated_tokens": int(r["estimated_tokens"]),
                "schema_bytes": int(r["schema_bytes"]),
            }
            for r in heaviest_tools
        ],
    }


def format_token_audit_markdown(report: dict[str, Any]) -> str:
    """Format a Token Bloat Audit report as clean terminal/Markdown text."""
    s = report["summary"]
    lines = [
        "# MCP Token Bloat Audit Report",
        "",
        f"- **Indexed Servers**: {s['indexed_servers']}",
        f"- **Indexed Tools**: {s['indexed_tools']}",
        f"- **Direct tool schema estimate**: ~{s['direct_total_tokens']:,} tokens ({s['direct_total_bytes']:,} bytes)",
        f"- **Via mcp-slim-gateway ({s['gateway_meta_tool_count']} meta-tools)**: ~{s['gateway_total_tokens']:,} tokens ({s['gateway_total_bytes']:,} bytes)",
        f"- **Estimated schema delta**: **~{s['saved_tokens_per_turn']:,} schema tokens ({s['saved_pct']}%)**",
        "",
        "## Per-Server Breakdown",
        "",
        "| Server | Tools | Est. Tokens | Share |",
        "| --- | ---: | ---: | ---: |",
    ]
    for srv in report["servers"]:
        lines.append(
            f"| `{srv['server']}` | {srv['tool_count']} | {srv['estimated_tokens']:,} | {srv['share_pct']}% |"
        )
    if report["heaviest_tools"]:
        lines.extend(
            [
                "",
                "## Top Heaviest Tools",
                "",
                "| Tool ID | Est. Tokens | Schema Bytes |",
                "| --- | ---: | ---: |",
            ]
        )
        for t in report["heaviest_tools"]:
            lines.append(f"| `{t['tool_id']}` | {t['estimated_tokens']:,} | {t['schema_bytes']:,} |")
    return "\n".join(lines) + "\n"
