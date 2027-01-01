"""Lazy-loading downstream MCP stdio session manager with idle subprocess auto-reaping."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from dataclasses import dataclass
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .catalog import ToolCatalog
from .config import DownstreamServerConfig, GatewayConfig

logger = logging.getLogger("mcp_slim_gateway.runtime")


def _build_stdio_params(cfg: DownstreamServerConfig) -> StdioServerParameters:
    env: dict[str, str] | None = None
    if cfg.env:
        env = dict(os.environ)
        env.update(cfg.env)
    return StdioServerParameters(
        command=cfg.command,
        args=list(cfg.args),
        env=env,
        cwd=cfg.cwd,
    )


def _serialize_tool_obj(tool: Any) -> dict[str, Any]:
    """Convert an MCP `Tool` model into plain JSON-serializable catalog fields."""
    name = getattr(tool, "name", "")
    desc = getattr(tool, "description", "") or ""
    raw_schema = getattr(tool, "inputSchema", None)
    if raw_schema is None:
        raw_schema = getattr(tool, "input_schema", None)
    if hasattr(raw_schema, "model_dump"):
        schema = raw_schema.model_dump(by_alias=True, exclude_none=True)
    elif isinstance(raw_schema, dict):
        schema = raw_schema
    else:
        schema = {"type": "object", "properties": {}}

    raw_ann = getattr(tool, "annotations", None)
    if raw_ann is None:
        annotations: dict[str, Any] = {}
    elif hasattr(raw_ann, "model_dump"):
        annotations = raw_ann.model_dump(by_alias=True, exclude_none=True)
    elif isinstance(raw_ann, dict):
        annotations = raw_ann
    else:
        annotations = {}

    return {
        "name": name,
        "description": desc,
        "inputSchema": schema,
        "annotations": annotations,
    }


def _serialize_call_result(call_res: Any) -> dict[str, Any]:
    """Convert MCP `CallToolResult` into a compact JSON-serializable payload."""
    is_error = bool(getattr(call_res, "isError", getattr(call_res, "is_error", False)))
    structured = getattr(call_res, "structuredContent", getattr(call_res, "structured_content", None))
    content_items: list[dict[str, Any]] = []
    for item in getattr(call_res, "content", []) or []:
        if hasattr(item, "model_dump"):
            content_items.append(item.model_dump(mode="json", exclude_none=True))
        elif isinstance(item, dict):
            content_items.append(item)
        else:
            content_items.append({"type": "text", "text": str(item)})
    payload: dict[str, Any] = {
        "is_error": is_error,
        "content": content_items,
    }
    if structured is not None:
        payload["structured_content"] = structured
    return payload


@dataclass
class _ToolRequest:
    tool_name: str
    arguments: dict[str, Any]
    future: asyncio.Future[dict[str, Any]]


class _ServerRunner:
    """Dedicated single-task owner of one live downstream stdio MCP session.

    Owning `stdio_client` and `ClientSession` inside a single asyncio Task guarantees
    anyio cancel scopes are always entered and exited by the exact same task — both on
    normal shutdown and on automatic idle TTL expiration.
    """

    def __init__(
        self,
        server_name: str,
        server_cfg: DownstreamServerConfig,
        idle_ttl_seconds: float,
        startup_timeout_seconds: float,
        call_timeout_seconds: float,
        on_stopped: Any,
    ) -> None:
        self.server_name = server_name
        self.server_cfg = server_cfg
        self.idle_ttl_seconds = idle_ttl_seconds
        self.startup_timeout_seconds = startup_timeout_seconds
        self.call_timeout_seconds = call_timeout_seconds
        self._on_stopped = on_stopped

        self._queue: asyncio.Queue[_ToolRequest | None] = asyncio.Queue()
        self._ready = asyncio.Event()
        self._startup_error: BaseException | None = None
        self._task: asyncio.Task[None] | None = None

        self.started_at: float = 0.0
        self.last_used_at: float = 0.0
        self.call_count: int = 0
        self.stop_reason: str | None = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"mcp-slim:{self.server_name}")
        await self._ready.wait()
        if self._startup_error is not None:
            raise RuntimeError(
                f"Failed to start downstream MCP server '{self.server_name}': {self._startup_error}"
            ) from self._startup_error

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self.is_running:
            raise RuntimeError(f"Downstream MCP server '{self.server_name}' is not running.")
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        await self._queue.put(_ToolRequest(tool_name=tool_name, arguments=arguments, future=fut))
        return await fut

    async def stop(self) -> None:
        if self._task is None or self._task.done():
            return
        await self._queue.put(None)
        try:
            await asyncio.wait_for(self._task, timeout=5.0)
        except asyncio.TimeoutError:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    async def _run(self) -> None:
        params = _build_stdio_params(self.server_cfg)
        try:
            async with stdio_client(params, errlog=sys.stderr) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await asyncio.wait_for(
                        session.initialize(),
                        timeout=self.startup_timeout_seconds,
                    )
                    now = time.monotonic()
                    self.started_at = now
                    self.last_used_at = now
                    self._ready.set()

                    while True:
                        try:
                            req = await asyncio.wait_for(
                                self._queue.get(),
                                timeout=self.idle_ttl_seconds,
                            )
                        except asyncio.TimeoutError:
                            self.stop_reason = "idle_timeout"
                            logger.info(
                                "Auto-reaping idle downstream MCP server '%s' after %.1fs",
                                self.server_name,
                                self.idle_ttl_seconds,
                            )
                            break

                        if req is None:
                            self.stop_reason = "shutdown"
                            break

                        self.last_used_at = time.monotonic()
                        try:
                            raw_res = await asyncio.wait_for(
                                session.call_tool(req.tool_name, req.arguments),
                                timeout=self.call_timeout_seconds,
                            )
                            self.call_count += 1
                            self.last_used_at = time.monotonic()
                            if not req.future.done():
                                req.future.set_result(_serialize_call_result(raw_res))
                        except Exception as exc:
                            if not req.future.done():
                                req.future.set_exception(exc)
        except BaseException as exc:
            self.stop_reason = f"error: {exc}"
            if not self._ready.is_set():
                self._startup_error = exc
                self._ready.set()
            # Fail any queued requests cleanly
            while not self._queue.empty():
                pending = self._queue.get_nowait()
                if pending is not None and not pending.future.done():
                    pending.future.set_exception(RuntimeError(f"Server '{self.server_name}' exited: {exc}"))
        finally:
            self._on_stopped(self.server_name, self)


class DownstreamPool:
    """Manages lazy startup, warm session reuse, idle reaping, and shutdown of downstream MCPs."""

    def __init__(self, config: GatewayConfig) -> None:
        self.config = config
        self._runners: dict[str, _ServerRunner] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._stats_spawn_count: dict[str, int] = {}
        self._stats_reap_count: dict[str, int] = {}
        self._stats_total_calls: dict[str, int] = {}

    def _get_lock(self, server_name: str) -> asyncio.Lock:
        lock = self._locks.get(server_name)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[server_name] = lock
        return lock

    def _on_runner_stopped(self, server_name: str, runner: _ServerRunner) -> None:
        if self._runners.get(server_name) is runner:
            del self._runners[server_name]
        if runner.stop_reason == "idle_timeout":
            self._stats_reap_count[server_name] = self._stats_reap_count.get(server_name, 0) + 1

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        if server_name not in self.config.servers:
            raise KeyError(f"Downstream server '{server_name}' is not configured.")
        srv_cfg = self.config.servers[server_name]
        if not srv_cfg.enabled:
            raise RuntimeError(f"Downstream server '{server_name}' is disabled.")

        lock = self._get_lock(server_name)
        async with lock:
            runner = self._runners.get(server_name)
            if runner is None or not runner.is_running:
                idle_ttl = srv_cfg.idle_ttl_seconds or self.config.idle_ttl_seconds
                startup_timeout = srv_cfg.startup_timeout_seconds or self.config.startup_timeout_seconds
                runner = _ServerRunner(
                    server_name=server_name,
                    server_cfg=srv_cfg,
                    idle_ttl_seconds=idle_ttl,
                    startup_timeout_seconds=startup_timeout,
                    call_timeout_seconds=self.config.call_timeout_seconds,
                    on_stopped=self._on_runner_stopped,
                )
                await runner.start()
                self._runners[server_name] = runner
                self._stats_spawn_count[server_name] = self._stats_spawn_count.get(server_name, 0) + 1

        res = await runner.call_tool(tool_name, arguments)
        self._stats_total_calls[server_name] = self._stats_total_calls.get(server_name, 0) + 1
        return res

    def status_snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        servers_info: list[dict[str, Any]] = []
        warm_count = 0
        for name, srv_cfg in sorted(self.config.servers.items()):
            runner = self._runners.get(name)
            running = bool(runner is not None and runner.is_running)
            if running:
                warm_count += 1
            idle_sec = round(now - runner.last_used_at, 1) if (running and runner is not None) else None
            ttl = srv_cfg.idle_ttl_seconds or self.config.idle_ttl_seconds
            servers_info.append(
                {
                    "server": name,
                    "enabled": srv_cfg.enabled,
                    "state": "warm" if running else "sleeping",
                    "read_only": srv_cfg.read_only or self.config.security.global_read_only,
                    "idle_seconds": idle_sec,
                    "idle_ttl_seconds": ttl,
                    "spawn_count": self._stats_spawn_count.get(name, 0),
                    "idle_reap_count": self._stats_reap_count.get(name, 0),
                    "total_calls": self._stats_total_calls.get(name, 0),
                }
            )
        return {
            "configured_servers": len(self.config.servers),
            "warm_servers": warm_count,
            "sleeping_servers": len(self.config.servers) - warm_count,
            "servers": servers_info,
        }

    async def close_all(self) -> None:
        runners = list(self._runners.values())
        if not runners:
            return
        await asyncio.gather(*(r.stop() for r in runners), return_exceptions=True)
        self._runners.clear()


async def index_one_server(
    server_name: str,
    server_cfg: DownstreamServerConfig,
    catalog: ToolCatalog,
    *,
    startup_timeout: float = 25.0,
) -> dict[str, Any]:
    """Start one downstream MCP server transiently, index its tools, and shut it down immediately."""
    params = _build_stdio_params(server_cfg)
    async with stdio_client(params, errlog=sys.stderr) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await asyncio.wait_for(session.initialize(), timeout=startup_timeout)
            tools_resp = await asyncio.wait_for(session.list_tools(), timeout=startup_timeout)
            serialized = [_serialize_tool_obj(t) for t in tools_resp.tools]
            return catalog.replace_server_tools(
                server_name,
                serialized,
                server_description=server_cfg.description,
                tags=server_cfg.tags,
            )


async def index_configured_servers(
    config: GatewayConfig,
    catalog: ToolCatalog,
    *,
    only_server: str | None = None,
) -> dict[str, Any]:
    """Index all enabled (or one targeted) configured servers and immediately stop each process."""
    targets: list[tuple[str, DownstreamServerConfig]] = []
    for name, srv_cfg in sorted(config.servers.items()):
        if only_server and name != only_server:
            continue
        if not srv_cfg.enabled:
            continue
        targets.append((name, srv_cfg))

    indexed: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []

    for name, srv_cfg in targets:
        timeout = srv_cfg.startup_timeout_seconds or config.startup_timeout_seconds
        try:
            info = await index_one_server(name, srv_cfg, catalog, startup_timeout=timeout)
            indexed.append(info)
        except Exception as exc:
            failed.append({"server": name, "error": str(exc)})

    return {
        "indexed": indexed,
        "failed": failed,
        "indexed_server_count": len(indexed),
        "failed_server_count": len(failed),
    }
