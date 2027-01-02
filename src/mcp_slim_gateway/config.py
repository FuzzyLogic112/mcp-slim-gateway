"""Configuration models, multi-client MCP importers, and client install snippet builders."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]


SELF_SERVER_NAMES = frozenset(
    {
        "mcp-slim",
        "mcp_slim",
        "mcp-slim-gateway",
        "mcp_slim_gateway",
    }
)


class DownstreamServerConfig(BaseModel):
    """Configuration for one managed downstream local stdio MCP server."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    command: str = Field(..., min_length=1, description="Executable command to spawn the downstream MCP server.")
    args: list[str] = Field(default_factory=list, description="CLI arguments passed to command.")
    env: dict[str, str] = Field(default_factory=dict, description="Optional environment variables for the subprocess.")
    env_vars: list[str] = Field(default_factory=list, description="Explicit names of additional parent environment variables to forward.")
    cwd: str | None = Field(default=None, description="Optional working directory.")
    enabled: bool = Field(default=True, description="Whether this server is active in the gateway.")
    description: str = Field(default="", description="Optional short note describing this server's domain.")
    tags: list[str] = Field(default_factory=list, description="Optional search tags (supports Chinese & English).")
    idle_ttl_seconds: float | None = Field(
        default=None,
        gt=0,
        description="Per-server override for idle subprocess shutdown timeout in seconds.",
    )
    startup_timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        description="Per-server override for startup/initialize timeout in seconds.",
    )
    read_only: bool = Field(
        default=False,
        description="When True, blocks mutating/non-read-only tools on this server.",
    )
    allowed_tools: list[str] | None = Field(
        default=None,
        description="Explicit reviewed list of allowed tools; null means unrestricted, [] means deny all.",
    )
    blocked_tools: list[str] = Field(
        default_factory=list,
        description="Optional blacklist of tool names (without server prefix) denied on this server.",
    )


class SecurityConfig(BaseModel):
    """Global policy and output-redaction settings for the gateway."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    global_read_only: bool = Field(
        default=False,
        description="When True, blocks mutating tools across ALL downstream servers.",
    )
    redact_secrets: bool = Field(
        default=True,
        description="When True, redacts common API keys, tokens, and private keys from downstream tool outputs.",
    )
    max_output_chars: int = Field(
        default=32000,
        ge=256,
        description="Maximum character length of tool output returned to the LLM before safe truncation.",
    )


class GatewayConfig(BaseModel):
    """Top-level configuration persisted in `~/.mcp-slim/config.json`."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    version: int = 1
    catalog_path: str | None = Field(
        default=None,
        description="Path to local SQLite tool catalog. Defaults to `catalog.db` next to config.json.",
    )
    idle_ttl_seconds: float = Field(
        default=300.0,
        gt=0,
        description="Default idle seconds before a warm downstream stdio subprocess is automatically closed.",
    )
    startup_timeout_seconds: float = Field(
        default=25.0,
        gt=0,
        description="Default timeout in seconds when starting or indexing a downstream MCP server.",
    )
    call_timeout_seconds: float = Field(
        default=60.0,
        gt=0,
        description="Default timeout in seconds for a single downstream tool invocation.",
    )
    queue_timeout_seconds: float | None = Field(
        default=None, gt=0,
        description="Maximum wait for a busy server before dispatch (defaults to call_timeout_seconds).",
    )
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    servers: dict[str, DownstreamServerConfig] = Field(default_factory=dict)

    def resolve_catalog_path(self, config_path: Path) -> Path:
        if self.catalog_path:
            p = Path(self.catalog_path).expanduser()
            return p if p.is_absolute() else (config_path.parent / p).resolve()
        return (config_path.parent / "catalog.db").resolve()


def default_config_path() -> Path:
    env_override = os.environ.get("MCP_SLIM_CONFIG")
    if env_override:
        return Path(env_override).expanduser().resolve()
    return (Path.home() / ".mcp-slim" / "config.json").resolve()


def load_config(config_path: Path | str | None = None) -> tuple[GatewayConfig, Path]:
    path = Path(config_path).expanduser().resolve() if config_path else default_config_path()
    if not path.exists():
        return GatewayConfig(), path
    raw = json.loads(path.read_text(encoding="utf-8"))
    cfg = GatewayConfig.model_validate(raw)
    if any(_is_self_server(n, s.command, s.args) for n, s in cfg.servers.items()):
        raise ValueError("Recursive gateway configuration")
    return cfg, path


def server_config_fingerprint(config: DownstreamServerConfig) -> str:
    """Digest the exact server configuration without placing launch credentials in catalog metadata."""
    payload = json.dumps(config.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _atomic_private_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".mcp-slim-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def save_config(config: GatewayConfig, config_path: Path | str | None = None, *, backup: bool = True) -> Path:
    path = Path(config_path).expanduser().resolve() if config_path else default_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and path.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        bak = path.with_name(f"{path.stem}.bak.{stamp}{path.suffix}")
        _atomic_private_write(bak, path.read_text(encoding="utf-8"))
    _atomic_private_write(path, json.dumps(config.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n")
    return path


ClientKind = Literal["gemini", "codex", "cursor", "claude", "json"]


def default_client_config_path(client: ClientKind) -> Path:
    home = Path.home()
    if client == "gemini":
        return home / ".gemini" / "settings.json"
    if client == "codex":
        return home / ".codex" / "config.toml"
    if client == "cursor":
        return home / ".cursor" / "mcp.json"
    if client == "claude":
        if os.name == "nt":
            appdata = os.environ.get("APPDATA")
            if appdata:
                return Path(appdata) / "Claude" / "claude_desktop_config.json"
        return home / ".claude.json"
    raise ValueError("Client type 'json' requires an explicit --source path.")


def _is_self_server(name: str, cmd: str, args: list[str]) -> bool:
    if name.lower() in SELF_SERVER_NAMES:
        return True
    cmd_stem = Path(cmd).stem.lower()
    if cmd_stem in SELF_SERVER_NAMES:
        return True
    for idx, arg in enumerate(args):
        low = arg.lower()
        if low == "-m" and idx + 1 < len(args) and args[idx + 1].lower() in {"mcp_slim_gateway", "mcp_slim_gateway.cli", "mcp_slim_gateway.server"}:
            return True
    return False


def parse_client_servers(source_path: Path, client: ClientKind) -> tuple[dict[str, DownstreamServerConfig], list[str]]:
    """Parse stdio MCP server definitions from Gemini/Codex/Cursor/Claude/generic JSON configs."""
    if not source_path.exists():
        raise FileNotFoundError(f"Client config file not found: {source_path}")

    skipped: list[str] = []
    parsed_servers: dict[str, DownstreamServerConfig] = {}

    if client == "codex" or source_path.suffix.lower() == ".toml":
        data = tomllib.loads(source_path.read_text(encoding="utf-8"))
        raw_map = data.get("mcp_servers", {})
    else:
        data = json.loads(source_path.read_text(encoding="utf-8"))
        raw_map = data.get("mcpServers") or data.get("servers") or {}

    if not isinstance(raw_map, dict):
        return {}, ["Top-level MCP server table is not a dictionary."]

    for name, entry in raw_map.items():
        if not isinstance(entry, dict):
            skipped.append(f"{name}: entry is not an object")
            continue
        cmd = entry.get("command")
        if not cmd or not isinstance(cmd, str):
            skipped.append(f"{name}: non-stdio entry (missing 'command', e.g., HTTP/SSE URL)")
            continue
        args = entry.get("args") or []
        if not isinstance(args, list) or any(not isinstance(a, str) for a in args):
            skipped.append(f"{name}: invalid launch arguments")
            continue
        if _is_self_server(name, cmd, args):
            skipped.append(f"{name}: skipped self-reference to avoid gateway recursion")
            continue
        # Do not silently discard client-specific approval or isolation controls.
        supported_fields = {
            "command", "args", "env", "cwd", "enabled", "disabled",
            "enabled_tools", "disabled_tools", "env_vars", "allowed_tools",
            "blocked_tools", "read_only", "includeTools", "excludeTools",
        }
        if set(entry) - supported_fields:
            skipped.append(f"{name}: unsupported client settings; review and configure manually")
            continue
        try:
            allowed_lists = [
                entry[k] for k in ("allowed_tools", "enabled_tools", "includeTools")
                if k in entry and entry[k] is not None
            ]
            blocked_lists = [
                entry[k] for k in ("blocked_tools", "disabled_tools", "excludeTools")
                if k in entry and entry[k] is not None
            ]
            if any(not isinstance(items, list) or any(not isinstance(x, str) for x in items)
                   for items in allowed_lists + blocked_lists):
                raise ValueError("Invalid tool filter")
            allowed = sorted(set.intersection(*(set(x) for x in allowed_lists))) if allowed_lists else None
            blocked = sorted(set.union(*(set(x) for x in blocked_lists))) if blocked_lists else []
            env_raw = entry.get("env") or {}
            env_vars = entry.get("env_vars") or []
            if not isinstance(env_raw, dict) or not isinstance(env_vars, list) or any(not isinstance(x, str) for x in env_vars):
                raise ValueError("Unsupported environment settings")
            if any(k in entry and not isinstance(entry[k], bool) for k in ("enabled", "disabled", "read_only")):
                raise ValueError("Invalid enabled/read-only settings")
            parsed_servers[name] = DownstreamServerConfig(
                command=cmd,
                args=args,
                env=env_raw,
                env_vars=env_vars,
                cwd=str(entry["cwd"]) if entry.get("cwd") else None,
                enabled=entry.get("enabled", True) and not entry.get("disabled", False),
                read_only=entry.get("read_only", False),
                allowed_tools=allowed,
                blocked_tools=blocked,
            )
        except (ValueError, TypeError):
            skipped.append(f"{name}: invalid or unsupported client settings")

    return parsed_servers, skipped


def import_from_client(
    client: ClientKind,
    *,
    source_path: Path | str | None = None,
    config_path: Path | str | None = None,
    overwrite_existing: bool = False,
) -> dict[str, Any]:
    """Import downstream stdio servers from an existing AI client config into gateway config."""
    src = Path(source_path).expanduser().resolve() if source_path else default_client_config_path(client)
    cfg, cfg_path = load_config(config_path)
    discovered, skipped = parse_client_servers(src, client)

    imported: list[str] = []
    updated: list[str] = []
    kept_existing: list[str] = []

    for name, server_cfg in discovered.items():
        if name in cfg.servers:
            if overwrite_existing:
                cfg.servers[name] = server_cfg
                updated.append(name)
            else:
                kept_existing.append(name)
        else:
            cfg.servers[name] = server_cfg
            imported.append(name)

    save_config(cfg, cfg_path, backup=True)
    return {
        "client": client,
        "source_path": str(src),
        "config_path": str(cfg_path),
        "imported": imported,
        "updated": updated,
        "kept_existing": kept_existing,
        "skipped": skipped,
        "total_configured_servers": len(cfg.servers),
    }


def render_client_snippet(
    client: Literal["gemini", "codex", "cursor", "claude"],
    *,
    config_path: Path | str | None = None,
    python_executable: str = "python",
) -> str:
    """Render ready-to-paste client configuration snippet pointing to mcp-slim-gateway."""
    args = ["-m", "mcp_slim_gateway", "serve"]
    if config_path:
        args.extend(["--config", str(config_path)])

    if client == "codex":
        args_toml = ", ".join(json.dumps(a) for a in args)
        return (
            "[mcp_servers.mcp_slim_gateway]\n"
            f"command = {json.dumps(python_executable)}\n"
            f"args = [{args_toml}]\n"
        )

    # Gemini CLI prefers hyphenated alias without underscores; works cleanly for Cursor & Claude too.
    alias = "mcp-slim-gateway"
    payload = {
        "mcpServers": {
            alias: {
                "command": python_executable,
                "args": args,
            }
        }
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
