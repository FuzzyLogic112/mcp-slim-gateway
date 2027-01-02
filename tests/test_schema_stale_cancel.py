"""Synthetic downstream stdio regressions for pagination, stale cards, cancellation."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, closing
import json
from pathlib import Path
import sqlite3
import sys

import pytest

from mcp_slim_gateway.catalog import ToolCatalog
from mcp_slim_gateway.config import DownstreamServerConfig, GatewayConfig, SecurityConfig
from mcp_slim_gateway.runtime import index_configured_servers
from mcp_slim_gateway.server import create_gateway_server

FIXTURE = Path(__file__).resolve().parents[1] / "examples" / "schema_slow_fixture.py"
BUDGET = 3584


def events(root):
    path = root / "events.jsonl"
    if not path.exists():
        return []
    # Only consume complete lines: writer and reader are separate processes.
    return [json.loads(s) for s in path.read_bytes().splitlines(keepends=True) if s.endswith(b"\n")]


async def until_event(root, event, **fields):
    async def poll():
        while True:
            for row in events(root):
                if row["event"] == event and all(row.get(k) == v for k, v in fields.items()):
                    return row
            await asyncio.sleep(0.02)
    return await asyncio.wait_for(poll(), 5)


@asynccontextmanager
async def lab(root, timeout=8, **overrides):
    state = root / "revision.txt"
    state.write_text("synthetic first edition", encoding="utf-8")
    srv = DownstreamServerConfig(command=sys.executable, args=[str(FIXTURE), str(root / "events.jsonl"), str(state)])
    cfg = GatewayConfig(servers={"lab": srv}, call_timeout_seconds=timeout,
                        security=SecurityConfig(max_output_chars=BUDGET), **overrides)
    app, pool, db = create_gateway_server(cfg, root / "catalog.db")
    try:
        assert (await index_configured_servers(cfg, db))["failed_server_count"] == 0

        async def invoke(method, **args):
            result = await app.call_tool(method, args)
            if isinstance(result, tuple):  # FastMCP 1.x structured result
                return result[1]
            value = getattr(result, "structured_content", None)
            if value is None:
                value = getattr(result, "structuredContent", None)
            if value is not None:
                return value
            if isinstance(result, dict):
                return result
            content = getattr(result, "content", result)
            return json.loads(content[0].text)

        yield invoke, cfg, db
    finally:
        await pool.close_all()


def test_large_schema_bounded_pages_and_small_schema_compatibility(tmp_path):
    async def run():
        async with lab(tmp_path) as (invoke, _, db):
            small = await invoke("inspect_tool", tool_id="lab.fast")
            assert small["found"] and small["inputSchema"] == {"type": "object", "properties": {}}
            raw = db.get_tool("lab.large")["inputSchema"]
            assert 39_000 < len(json.dumps(raw).encode()) < 45_000
            # Omit pagination parameters for page one, as an existing client would.
            page = await invoke("inspect_tool", tool_id="lab.large")
            cursor, chunks, first_total = 0, [], page.get("schema_total_chars")
            for _ in range(400):
                assert len(json.dumps(page, ensure_ascii=True)) <= BUDGET
                assert page.get("schema_offset") == cursor, page.keys()
                chunk = page["schema_chunk"]
                assert chunk and page["schema_total_chars"] == first_total
                if cursor:
                    assert len(chunk) <= 1750
                chunks.append(chunk)
                cursor += len(chunk)
                if page["complete"]:
                    assert page["next_offset"] is None
                    break
                assert page.get("hint") and page["next_offset"] == cursor
                page = await invoke("inspect_tool", tool_id="lab.large", schema_offset=cursor,
                                    schema_max_chars=1750)
            else:
                pytest.fail("pagination did not terminate")
            full = "".join(chunks)
            assert len(chunks) > 1 and len(full) == first_total
            assert not any(v in full for v in ("FAKE_DEFAULT_001", "FAKE_EXAMPLE_002", "FAKE_SINGLE_003"))
            restored = json.loads(full)
            assert restored["properties"]["swatches"] == raw["properties"]["swatches"]
            assert restored["properties"]["password"]["type"] == "string"
    asyncio.run(run())


def test_legacy_catalog_migrates_in_place(tmp_path):
    path = tmp_path / "legacy.db"
    # Previous production schema, rather than the potentially already migrated new schema.
    with closing(sqlite3.connect(path)) as con:
        con.executescript("""
            CREATE TABLE tools(tool_id TEXT PRIMARY KEY, server TEXT NOT NULL, name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
                input_schema_json TEXT NOT NULL, annotations_json TEXT NOT NULL DEFAULT '{}',
                param_names TEXT NOT NULL DEFAULT '', read_only INTEGER NOT NULL DEFAULT 0,
                schema_bytes INTEGER NOT NULL DEFAULT 0, estimated_tokens INTEGER NOT NULL DEFAULT 0,
                indexed_at TEXT NOT NULL);
            INSERT INTO tools(tool_id, server, name, input_schema_json, indexed_at)
                VALUES('lab.fast', 'lab', 'fast', '{"type":"object"}', 'fixture');
        """)
    db = ToolCatalog(path)
    with closing(sqlite3.connect(path)) as con:
        assert "stale" in {r[1] for r in con.execute("PRAGMA table_info(tools)")}
    assert db.get_tool("lab.fast")["inputSchema"] == {"type": "object"}
    assert not db.get_tool("lab.fast")["stale"]


def test_changed_definition_marks_only_one_tool_until_reindex(tmp_path):
    async def run():
        async with lab(tmp_path) as (invoke, cfg, db):
            state = tmp_path / "revision.txt"
            state.write_text("synthetic second edition", encoding="utf-8")
            assert (await invoke("call_tool", tool_id="lab.fast"))["status"] != "ok"
            marked = await invoke("inspect_tool", tool_id="lab.fast")
            assert marked.get("stale") is True and "index" in json.dumps(marked).lower()
            cards = (await invoke("search_tools", query="fast"))["matches"]
            stale_card = next(row for row in cards if row["tool_id"] == "lab.fast")
            assert stale_card.get("stale") is True and "index" in json.dumps(stale_card).lower()
            assert not (await invoke("inspect_tool", tool_id="lab.slow")).get("stale")
            # Even reverting the tool definition remotely must not clear the explicit stale bit.
            state.write_text("synthetic first edition", encoding="utf-8")
            before = events(tmp_path)
            assert (await invoke("call_tool", tool_id="lab.fast"))["status"] != "ok"
            assert events(tmp_path) == before
            assert (await index_configured_servers(cfg, db))["failed_server_count"] == 0
            assert not (await invoke("inspect_tool", tool_id="lab.fast")).get("stale")
            assert (await invoke("call_tool", tool_id="lab.fast"))["status"] == "ok"
    asyncio.run(run())


@pytest.mark.parametrize("trigger", ["caller_cancel", "execution_timeout"])
def test_inflight_cancellation_is_sent_once_and_fast_call_recovers(tmp_path, trigger):
    async def run():
        async with lab(tmp_path, timeout=20 if trigger == "caller_cancel" else 1.5) as (invoke, _, __):
            pending = asyncio.create_task(invoke("call_tool", tool_id="lab.slow"))
            try:
                started = await until_event(tmp_path, "called", tool="slow")
                if trigger == "caller_cancel":
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                else:
                    result = await asyncio.wait_for(pending, 6)
                    assert result["status"] == "unknown_outcome", result
                    assert "操作可能已在下游执行，请核实后再重试" in json.dumps(result, ensure_ascii=False)
                await until_event(tmp_path, "cancelled", request=started["request"], pid=started["pid"])
                assert (await asyncio.wait_for(invoke("call_tool", tool_id="lab.fast"), 5))["status"] == "ok"
                seen = events(tmp_path)
                assert sum(x.get("tool") == "slow" for x in seen) == 1  # No hidden retries.
                assert len([x for x in seen if x["event"] == "cancelled" and x["request"] == started["request"]
                            and x["pid"] == started["pid"]]) == 1
                assert next(x["pid"] for x in seen if x.get("tool") == "fast") != started["pid"]
            finally:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
    asyncio.run(run())


def test_queue_timeout_does_not_dispatch_request(tmp_path):
    async def run():
        async with lab(tmp_path, timeout=10, queue_timeout_seconds=0.5) as (invoke, _, __):
            pending = asyncio.create_task(invoke("call_tool", tool_id="lab.slow"))
            try:
                await until_event(tmp_path, "called", tool="slow")
                result = await asyncio.wait_for(invoke("call_tool", tool_id="lab.fast"), 4)
                assert result["status"] == "queue_timeout", result
                assert not any(x.get("tool") == "fast" for x in events(tmp_path))
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        assert not any(x.get("tool") == "fast" for x in events(tmp_path))
    asyncio.run(run())


def test_queued_request_rechecks_stale_under_admission(tmp_path, monkeypatch):
    async def run():
        async with lab(tmp_path) as (invoke, cfg, db):
            (tmp_path / "revision.txt").write_text("flip", encoding="utf-8")
            first = asyncio.create_task(invoke("call_tool", tool_id="lab.fast"))
            second = None
            try:
                await until_event(tmp_path, "metadata_pending")
                # Ensure the second caller has captured the old (not yet stale) row.
                captured = asyncio.Event()
                original = db.get_tool

                def get_tool(tool_id):
                    row = original(tool_id)
                    if tool_id == "lab.fast" and row and not row["stale"]:
                        captured.set()
                    return row

                with monkeypatch.context() as patch:
                    patch.setattr(db, "get_tool", get_tool)
                    second = asyncio.create_task(invoke("call_tool", tool_id="lab.fast"))
                    await asyncio.wait_for(captured.wait(), 4)
                (tmp_path / "release").touch()
                rejected, queued = await asyncio.gather(first, second)
                assert rejected.get("stale") is True
                assert queued["status"] != "ok", queued
                assert not any(x.get("tool") == "fast" for x in events(tmp_path))
                assert db.get_tool("lab.fast")["stale"]
                assert (await invoke("call_tool", tool_id="lab.large"))["status"] == "ok"
                assert (await index_configured_servers(cfg, db))["failed_server_count"] == 0
                assert (await invoke("call_tool", tool_id="lab.fast"))["status"] == "ok"
            finally:
                (tmp_path / "release").touch()
                for pending in (first, second):
                    if pending is not None and not pending.done():
                        pending.cancel()
                await asyncio.gather(*(p for p in (first, second) if p is not None), return_exceptions=True)
    asyncio.run(run())


@pytest.mark.parametrize("revision", ["hold", "flip"])
def test_reindex_during_live_metadata_blocks_old_generation(tmp_path, revision):
    async def run():
        async with lab(tmp_path) as (invoke, cfg, db):
            old = db.get_tool("lab.fast")["indexed_at"]
            (tmp_path / "revision.txt").write_text(revision, encoding="utf-8")
            first = asyncio.create_task(invoke("call_tool", tool_id="lab.fast"))
            try:
                await until_event(tmp_path, "metadata_pending")
                # A new process can successfully re-index while a live request validates.
                assert (await index_configured_servers(cfg, db))["failed_server_count"] == 0
                current = db.get_tool("lab.fast")
                assert current["indexed_at"] != old and not current["stale"]
                (tmp_path / "release").touch()
                result = await first
                assert result["status"] != "ok", result
                assert not any(x.get("tool") == "fast" for x in events(tmp_path))
                assert not db.get_tool("lab.fast")["stale"]  # Don't poison the new generation.
                assert (await invoke("call_tool", tool_id="lab.fast"))["status"] == "ok"
            finally:
                (tmp_path / "release").touch()
                if not first.done():
                    first.cancel()
                await asyncio.gather(first, return_exceptions=True)
    asyncio.run(run())
