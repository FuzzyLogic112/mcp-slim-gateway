"""Lazy-loading downstream MCP stdio session manager with idle subprocess auto-reaping."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager
from collections.abc import Callable
import time
from dataclasses import dataclass
from typing import Any

from anyio import fail_after
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client, get_default_environment
from mcp.types import PaginatedRequestParams
from jsonschema.validators import validator_for
from referencing import Registry

from .catalog import ToolCatalog
from .config import DownstreamServerConfig, GatewayConfig, server_config_fingerprint

logger = logging.getLogger("mcp_slim_gateway.runtime")


def _build_stdio_params(cfg: DownstreamServerConfig) -> StdioServerParameters:
    env = get_default_environment()
    env.update({key: os.environ[key] for key in cfg.env_vars if key in os.environ})
    env.update(cfg.env)
    return StdioServerParameters(
        command=cfg.command,
        args=list(cfg.args),
        env=env,
        cwd=cfg.cwd,
    )


@asynccontextmanager
async def _stdio_session(params: StdioServerParameters):
    # Downstream stderr can contain raw credentials or user data. Do not forward it.
    with open(os.devnull, "w", encoding="utf-8") as sink:
        async with stdio_client(params, errlog=sink) as streams:
            yield streams


async def list_all_tools(session: ClientSession, timeout: float) -> list[dict[str, Any]]:
    async def collect() -> list[dict[str, Any]]:
        cursor = None
        cursors: set[str] = set()
        result = []
        names: set[str] = set()
        for _ in range(1000):
            if cursor is None:
                page = await session.list_tools()
            else:
                try:
                    page = await session.list_tools(params=PaginatedRequestParams(cursor=cursor))
                except TypeError:
                    page = await session.list_tools(cursor=cursor)
            for tool in page.tools:
                row = _serialize_tool_obj(tool)
                if not row["name"] or row["name"] in names:
                    raise ValueError("Invalid or duplicate downstream tool name")
                names.add(row["name"])
                result.append(row)
            cursor = getattr(page, "nextCursor", None) or getattr(page, "next_cursor", None)
            if not cursor:
                return result
            if cursor in cursors:
                raise ValueError("Repeated downstream pagination cursor")
            cursors.add(cursor)
        raise ValueError("Downstream pagination exceeded 1000 pages")
    return await asyncio.wait_for(collect(), timeout=timeout)


def valid_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> bool:
    try:
        cls = validator_for(schema)
        cls.check_schema(schema)
        # Only local references are resolved; no network registry or schema fetch.
        return cls(schema, registry=Registry()).is_valid(arguments)
    except Exception:
        return False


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


class MetadataChanged(RuntimeError):
    """The live tool no longer matches the indexed definition."""


class CatalogChanged(RuntimeError):
    """Admission snapshot is stale or was invalidated by concurrent re-indexing."""

    def __init__(self, status: str) -> None:
        super().__init__("Catalog changed while waiting; review the current tool")
        self.stale = status == "stale"


class QueueTimeout(RuntimeError):
    """The request never acquired the downstream server; no call was sent."""


class UnknownOutcome(RuntimeError):
    """The tool call was dispatched and its outcome is not confirmed."""


class _DispatchStream:
    """Observe wire IDs, not private SDK counters. One active call per session."""

    def __init__(self, target):
        self.target = target
        self.reset()

    def reset(self):
        self.call_id = None
        self.cancel_sent = False

    async def __aenter__(self):
        await self.target.__aenter__()
        return self

    async def __aexit__(self, *exc):
        return await self.target.__aexit__(*exc)

    async def send(self, envelope):
        msg = getattr(envelope.message, "root", envelope.message)
        await self.target.send(envelope)
        if getattr(msg, "method", None) == "tools/call":
            self.call_id = msg.id
        elif getattr(msg, "method", None) == "notifications/cancelled":
            self.cancel_sent = (msg.params or {}).get("requestId") == self.call_id

    async def cancel_if_needed(self, session):
        if self.call_id is None or self.cancel_sent:
            return
        # SDK 2.x normally emits the notification itself when the task is
        # cancelled. SDK 1.x only drops its local response waiter.
        params = types.CancelledNotificationParams.model_validate(
            {"requestId": self.call_id, "reason": "gateway call abandoned"}
        )
        note = types.CancelledNotification(params=params)
        if hasattr(types.ClientNotification, "model_validate"):  # SDK 1.x root model
            note = types.ClientNotification(note)
        try:
            await asyncio.wait_for(session.send_notification(note), timeout=0.5)
        except Exception:
            # Transport may already be gone. No rollback or safe retry implied.
            logger.debug("Cancellation notification could not be delivered")


@dataclass
class _ToolRequest:
    tool_name: str
    arguments: dict[str, Any]
    future: asyncio.Future[dict[str, Any]]
    expected: dict[str, Any]
    verify_catalog: Callable[[], None]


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
        self._accepting = True

    @property
    def is_alive(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def is_running(self) -> bool:
        return self._accepting and self.is_alive

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"mcp-slim:{self.server_name}")
        await self._ready.wait()
        if self._startup_error is not None:
            raise RuntimeError(
                f"Failed to start downstream MCP server '{self.server_name}': {self._startup_error}"
            ) from self._startup_error

    async def call_tool(self, tool_name: str, arguments: dict[str, Any], expected: dict[str, Any],
                        verify_catalog: Callable[[], None]) -> dict[str, Any]:
        if not self.is_running:
            raise RuntimeError(f"Downstream MCP server '{self.server_name}' is not running.")
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        await self._queue.put(_ToolRequest(tool_name=tool_name, arguments=arguments, future=fut, expected=expected,
                                          verify_catalog=verify_catalog))
        try:
            return await fut
        except asyncio.CancelledError:
            # Invalidate BEFORE releasing admission. The next caller must never
            # queue behind an abandoned call, even during transport teardown.
            self._accepting = False
            self._queue.put_nowait(None)
            raise

    async def stop(self) -> None:
        if self._task is None or self._task.done():
            return
        self._accepting = False
        await self._queue.put(None)
        try:
            await asyncio.wait_for(self._task, timeout=5.0)
        except asyncio.TimeoutError:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    async def _checked_call(self, session, req):
        current = next((row for row in await list_all_tools(session, self.call_timeout_seconds)
                        if row["name"] == req.tool_name), None)
        if req.future.cancelled():
            return None  # Never dispatch work abandoned while reading metadata.
        # Re-index also runs in another process. Read the current generation again
        # after the async tools/list round trip, just before issuing tools/call.
        req.verify_catalog()
        if current is None or any(current[k] != req.expected[k] for k in ("description", "inputSchema", "annotations")):
            raise MetadataChanged("Downstream tool metadata changed; re-index and review")
        return await session.call_tool(req.tool_name, req.arguments)

    async def _execute(self, session, wire, req):
        wire.reset()
        work = asyncio.create_task(self._checked_call(session, req))
        try:
            done, _ = await asyncio.wait((work, req.future), timeout=self.call_timeout_seconds,
                                         return_when=asyncio.FIRST_COMPLETED)
            if work in done:
                try:
                    return work.result()
                except Exception as exc:
                    if wire.call_id is not None:
                        # Includes EOF and a result that could not be decoded.
                        self._accepting = False
                        raise UnknownOutcome("Downstream result not confirmed") from exc
                    raise
            self._accepting = False
            if wire.call_id is not None:
                raise UnknownOutcome("Downstream result not confirmed")
            raise TimeoutError("Downstream request stopped before tool dispatch")
        finally:
            if not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                await wire.cancel_if_needed(session)

    async def _run(self) -> None:
        params = _build_stdio_params(self.server_cfg)
        req = None
        try:
            async with _stdio_session(params) as (read_stream, write_stream):
                wire = _DispatchStream(write_stream)
                async with ClientSession(read_stream, wire) as session:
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
                            self._accepting = False
                            self.stop_reason = "idle_timeout"
                            logger.info(
                                "Auto-reaping idle downstream MCP server '%s' after %.1fs",
                                "[local server]",
                                self.idle_ttl_seconds,
                            )
                            break

                        if req is None:
                            self.stop_reason = "shutdown"
                            break

                        if req.future.cancelled():
                            continue
                        self.last_used_at = time.monotonic()
                        try:
                            raw_res = await self._execute(session, wire, req)
                            if req.future.cancelled():
                                self.stop_reason = "caller_cancelled"
                                break
                            self.call_count += 1
                            self.last_used_at = time.monotonic()
                            if not req.future.done():
                                req.future.set_result(_serialize_call_result(raw_res))
                        except Exception as exc:
                            if not req.future.done():
                                req.future.set_exception(exc)
                            if not self._accepting or isinstance(exc, (TimeoutError, ConnectionError)):
                                self._accepting = False
                                self.stop_reason = "call_failed"
                                break
        except BaseException as exc:
            self.stop_reason = "error"
            if not self._ready.is_set():
                self._startup_error = exc
                self._ready.set()
        finally:
            self._accepting = False
            if req is not None and not req.future.done():
                req.future.set_exception(RuntimeError("Downstream session closed"))
            while not self._queue.empty():
                pending = self._queue.get_nowait()
                if pending is not None and not pending.future.done():
                    pending.future.set_exception(RuntimeError("Downstream session closed"))
            self._on_stopped(self.server_name, self)



class DownstreamPool:
    """Manages lazy startup, warm session reuse, idle reaping, and shutdown of downstream MCPs."""

    def __init__(self, config: GatewayConfig) -> None:
        self.config = config
        self._runners: dict[str, _ServerRunner] = {}
        self._retiring: set[_ServerRunner] = set()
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
        self._retiring.discard(runner)
        if self._runners.get(server_name) is runner:
            del self._runners[server_name]
        if runner.stop_reason == "idle_timeout":
            self._stats_reap_count[server_name] = self._stats_reap_count.get(server_name, 0) + 1

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        expected: dict[str, Any],
        verify_catalog: Callable[[], None],
    ) -> dict[str, Any]:
        if server_name not in self.config.servers:
            raise KeyError(f"Downstream server '{server_name}' is not configured.")
        srv_cfg = self.config.servers[server_name]
        if not srv_cfg.enabled:
            raise RuntimeError(f"Downstream server '{server_name}' is disabled.")

        lock = self._get_lock(server_name)
        # Keep admission until the call is finished or definitively abandoned.
        # A waiter that times out here has not dispatched anything downstream.
        try:
            with fail_after(self.config.queue_timeout_seconds or self.config.call_timeout_seconds):
                await lock.acquire()
        except TimeoutError as exc:
            raise QueueTimeout("Downstream queue wait expired before dispatch") from exc
        try:
            # The caller may have captured its entry while a prior request was
            # checking live metadata. Never let that queued snapshot bypass stale.
            verify_catalog()
            runner = self._runners.get(server_name)
            if runner is not None and runner.is_alive and not runner.is_running:
                self._retiring.add(runner)  # Owned until its stdio teardown finishes.
                runner = None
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
                self._runners[server_name] = runner
                try:
                    await runner.start()
                except BaseException:
                    await runner.stop()
                    raise
                self._stats_spawn_count[server_name] = self._stats_spawn_count.get(server_name, 0) + 1

            res = await runner.call_tool(tool_name, arguments, expected, verify_catalog)
            self._stats_total_calls[server_name] = self._stats_total_calls.get(server_name, 0) + 1
            return res
        finally:
            lock.release()

    def status_snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        servers_info: list[dict[str, Any]] = []
        warm_count = 0
        for name, srv_cfg in sorted(self.config.servers.items()):
            runner = self._runners.get(name)
            running = bool(runner is not None and runner.is_alive)
            if running:
                warm_count += 1
            idle_sec = round(now - runner.last_used_at, 1) if (running and runner is not None) else None
            ttl = srv_cfg.idle_ttl_seconds or self.config.idle_ttl_seconds
            servers_info.append(
                {
                    "server": name,
                    "enabled": srv_cfg.enabled,
                    "state": ("warm" if runner.is_running else "closing") if running else "sleeping",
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
        runners = set(self._runners.values()) | self._retiring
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
    async with _stdio_session(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await asyncio.wait_for(session.initialize(), timeout=startup_timeout)
            serialized = await list_all_tools(session, startup_timeout)
            collisions = {
                existing["server"] for row in serialized
                if (existing := catalog.get_tool(f"{server_name}.{row['name']}")) is not None
                and existing["server"] != server_name
            }
            if collisions:
                for other in collisions:
                    catalog.mark_stale(other)
                raise ValueError("Ambiguous qualified tool ID")
            return catalog.replace_server_tools(
                server_name,
                serialized,
                server_description=server_cfg.description,
                tags=server_cfg.tags,
                config_fingerprint=server_config_fingerprint(server_cfg),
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

    if not only_server:
        for name in catalog.get_indexed_servers():
            if name not in config.servers or not config.servers[name].enabled:
                catalog.remove_server(name)
    elif not targets:
        return {"indexed": [], "failed": [{"server": only_server, "error": "Server not found or disabled"}],
                "indexed_server_count": 0, "failed_server_count": 1}

    indexed: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []

    for name, srv_cfg in targets:
        timeout = srv_cfg.startup_timeout_seconds or config.startup_timeout_seconds
        catalog.mark_stale(name)
        try:
            info = await index_one_server(name, srv_cfg, catalog, startup_timeout=timeout)
            indexed.append(info)
        except Exception as exc:
            catalog.mark_stale(name)
            failed.append({"server": name, "error": type(exc).__name__ + ": index failed (details withheld)"})

    return {
        "indexed": indexed,
        "failed": failed,
        "indexed_server_count": len(indexed),
        "failed_server_count": len(failed),
    }
