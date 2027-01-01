"""CLI for mcp-slim-gateway: init, import, index, audit, search, install-snippet, and serve."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

from . import __version__
from .catalog import ToolCatalog
from .config import (
    GatewayConfig,
    import_from_client,
    load_config,
    render_client_snippet,
    save_config,
)
from .runtime import index_configured_servers
from .server import get_gateway_meta_tool_specs, run_stdio_server
from .security import sanitize_output_value
from .tokens import build_token_audit_report, format_token_audit_markdown


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcp-slim",
        description=(
            "Zero-infra local stdio MCP lazy-loading gateway, Token Bloat auditor, "
            "and idle subprocess reaper."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--config",
        default=None,
        help="Path to gateway config JSON (default: ~/.mcp-slim/config.json or $MCP_SLIM_CONFIG).",
    )
    parser.add_argument(
        "--idle-ttl",
        type=float,
        default=None,
        help="Override idle subprocess shutdown timeout in seconds (when serving).",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Enforce global read-only mode across all downstream servers (when serving).",
    )

    sub = parser.add_subparsers(dest="command")

    # init
    p_init = sub.add_parser("init", help="Create a starter gateway config file.")
    p_init.add_argument("--config", default=None, help="Target config path.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config (backs up first).")

    # import
    p_imp = sub.add_parser("import", help="Import stdio MCP servers from an existing AI client config.")
    p_imp.add_argument(
        "--from",
        dest="client",
        required=True,
        choices=["gemini", "codex", "cursor", "claude", "json"],
        help="Source client format.",
    )
    p_imp.add_argument("--source", default=None, help="Explicit path to source client config file.")
    p_imp.add_argument("--config", default=None, help="Target gateway config path.")
    p_imp.add_argument("--overwrite", action="store_true", help="Overwrite already-imported server names.")

    # index
    p_idx = sub.add_parser("index", help="Index downstream MCP tool schemas into local SQLite catalog.")
    p_idx.add_argument("--config", default=None, help="Gateway config path.")
    p_idx.add_argument("--server", default=None, help="Index only a single named server.")

    # audit
    p_aud = sub.add_parser("audit", help="Print Token Bloat Audit report (direct vs gateway).")
    p_aud.add_argument("--config", default=None, help="Gateway config path.")
    p_aud.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p_aud.add_argument("--top", type=int, default=10, help="Number of heaviest tools to list.")

    # search
    p_search = sub.add_parser("search", help="Test bilingual local catalog search without spawning servers.")
    p_search.add_argument("query", help="Search query (English or Chinese).")
    p_search.add_argument("--config", default=None, help="Gateway config path.")
    p_search.add_argument("--server", default=None, help="Filter by server name.")
    p_search.add_argument("--limit", type=int, default=8)

    # install-snippet
    p_snip = sub.add_parser("install-snippet", help="Print ready-to-paste client MCP configuration snippet.")
    p_snip.add_argument("--client", required=True, choices=["gemini", "codex", "cursor", "claude"])
    p_snip.add_argument("--config", default=None, help="Optional explicit gateway config path to embed.")
    p_snip.add_argument("--python", default="python", help="Python command to embed (default: python).")

    # serve
    p_srv = sub.add_parser("serve", help="Run the local stdio MCP gateway server.")
    p_srv.add_argument("--config", default=None, help="Gateway config path.")
    p_srv.add_argument("--idle-ttl", type=float, default=None, help="Override idle TTL seconds.")
    p_srv.add_argument("--read-only", action="store_true", help="Enforce global read-only policy.")

    return parser


def main(argv: list[str] | None = None) -> None:
    # SDK exception/log text can include downstream user data. The CLI emits safe summaries.
    logging.disable(logging.CRITICAL)
    try:
        _main(argv)
    except Exception as exc:
        print(f"mcp-slim: {type(exc).__name__} (details withheld; check local configuration)", file=sys.stderr)
        raise SystemExit(1) from None


def _main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)

    cfg_path = getattr(args, "config", None)
    cmd = args.command or "serve"

    if cmd == "serve":
        run_stdio_server(
            cfg_path,
            idle_ttl_override=getattr(args, "idle_ttl", None),
            force_read_only=bool(getattr(args, "read_only", False)),
        )
        return

    if cmd == "init":
        existing, resolved = load_config(cfg_path)
        if resolved.exists() and not args.force:
            print(json.dumps({"status": "exists", "config_path": str(resolved)}, ensure_ascii=False, indent=2))
            return
        saved = save_config(GatewayConfig(), resolved, backup=True)
        print(json.dumps({"status": "created", "config_path": str(saved)}, ensure_ascii=False, indent=2))
        return

    if cmd == "import":
        res = import_from_client(
            args.client,
            source_path=args.source,
            config_path=cfg_path,
            overwrite_existing=bool(args.overwrite),
        )
        clean, _, _ = sanitize_output_value(res, redact=True, max_chars=32000)
        print(json.dumps(clean, ensure_ascii=False, indent=2))
        return

    if cmd == "index":
        cfg, resolved = load_config(cfg_path)
        catalog = ToolCatalog(cfg.resolve_catalog_path(resolved))
        res = asyncio.run(index_configured_servers(cfg, catalog, only_server=args.server))
        audit = build_token_audit_report(catalog.active_tools(cfg), get_gateway_meta_tool_specs())
        res["token_summary"] = audit["summary"]
        safe, _, _ = sanitize_output_value(res, redact=cfg.security.redact_secrets, max_chars=cfg.security.max_output_chars)
        print(json.dumps(safe, ensure_ascii=False, indent=2))
        if res["failed_server_count"]:
            raise SystemExit(1)
        return

    if cmd == "audit":
        cfg, resolved = load_config(cfg_path)
        catalog = ToolCatalog(cfg.resolve_catalog_path(resolved))
        report = build_token_audit_report(
            catalog.active_tools(cfg),
            get_gateway_meta_tool_specs(),
            top_n=args.top,
        )
        report, _, truncated = sanitize_output_value(report, redact=cfg.security.redact_secrets, max_chars=cfg.security.max_output_chars)
        if args.format == "json" or truncated:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(format_token_audit_markdown(report))
        return

    if cmd == "search":
        cfg, resolved = load_config(cfg_path)
        catalog = ToolCatalog(cfg.resolve_catalog_path(resolved))
        enabled = catalog.active_servers(cfg)
        matches = catalog.search_tools(args.query, server=args.server, limit=args.limit, enabled_servers=enabled)
        safe, _, _ = sanitize_output_value({"query": args.query, "matches": matches}, redact=cfg.security.redact_secrets, max_chars=cfg.security.max_output_chars)
        print(json.dumps(safe, ensure_ascii=False, indent=2))
        return

    if cmd == "install-snippet":
        print(
            render_client_snippet(
                args.client,
                config_path=cfg_path,
                python_executable=args.python,
            ),
            end="",
        )
        return

    parser.print_help(sys.stderr)
    raise SystemExit(2)


if __name__ == "__main__":
    main()
