"""Local SQLite tool catalog with bilingual (EN + ZH) weighted keyword search."""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import GatewayConfig, server_config_fingerprint
from .security import is_tool_read_only
from .tokens import estimate_tool_schema_tokens

_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
_CAMEL_SPLIT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|\b)|[A-Z]?[a-z]+|\d+")
_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")


def tokenize_bilingual(text: str) -> list[str]:
    """Tokenize mixed English identifiers (snake/camel/kebab) and Chinese characters/bigrams."""
    if not text:
        return []
    tokens: list[str] = []

    for match in _ASCII_TOKEN_RE.finditer(text):
        word = match.group(0)
        low = word.lower()
        tokens.append(low)
        parts = _CAMEL_SPLIT_RE.findall(word)
        if len(parts) > 1:
            for p in parts:
                pl = p.lower()
                if pl != low:
                    tokens.append(pl)

    for match in _CJK_RUN_RE.finditer(text):
        run = match.group(0)
        # Emit individual CJK characters and 2-char bigrams for strong partial & phrase recall
        for ch in run:
            tokens.append(ch)
        for i in range(len(run) - 1):
            tokens.append(run[i : i + 2])

    return tokens


def _first_line(text: str, max_len: int = 140) -> str:
    clean = " ".join((text or "").strip().splitlines())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


class ToolCatalog:
    """SQLite-backed local tool index enabling zero-spawn search and token audits."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.db_path.exists():
            try:
                fd = os.open(self.db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # sqlite3.Connection.__exit__ only commits/rolls back, it does not close.
        # Keep transaction semantics while releasing the file handle immediately
        # even if a statement, commit, or schema migration raises an exception.
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.row_factory = sqlite3.Row
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS servers (
                    server TEXT PRIMARY KEY,
                    description TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    tool_count INTEGER NOT NULL DEFAULT 0,
                    indexed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tools (
                    tool_id TEXT PRIMARY KEY,
                    server TEXT NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    input_schema_json TEXT NOT NULL,
                    annotations_json TEXT NOT NULL DEFAULT '{}',
                    param_names TEXT NOT NULL DEFAULT '',
                    read_only INTEGER NOT NULL DEFAULT 0,
                    schema_bytes INTEGER NOT NULL DEFAULT 0,
                    estimated_tokens INTEGER NOT NULL DEFAULT 0,
                    indexed_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_tools_server ON tools(server);
                """
            )
            fields = {row["name"] for row in conn.execute("PRAGMA table_info(servers)")}
            if "config_fingerprint" not in fields:
                conn.execute("ALTER TABLE servers ADD COLUMN config_fingerprint TEXT")
            if "stale" not in fields:
                conn.execute("ALTER TABLE servers ADD COLUMN stale INTEGER NOT NULL DEFAULT 1")

            tool_fields = {row["name"] for row in conn.execute("PRAGMA table_info(tools)")}
            if "stale" not in tool_fields:
                conn.execute("ALTER TABLE tools ADD COLUMN stale INTEGER NOT NULL DEFAULT 0")

    def mark_tool_stale(self, tool_id: str, indexed_at: str) -> None:
        """Flag the observed index generation only; never poison a newer re-index."""
        with self._connect() as conn:
            conn.execute("UPDATE tools SET stale=1 WHERE tool_id=? AND indexed_at=?", (tool_id, indexed_at))

    def call_admission_status(self, expected: dict[str, Any], config: GatewayConfig) -> str:
        """Check the current row and server in one SQLite snapshot before dispatch."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT t.server, t.name, t.indexed_at, t.stale AS tool_stale, "
                "s.stale AS server_stale, s.config_fingerprint "
                "FROM tools t JOIN servers s ON s.server=t.server WHERE t.tool_id=?",
                (expected["tool_id"],),
            ).fetchone()
        cfg = config.servers.get(expected["server"])
        if (row is None or cfg is None or not cfg.enabled or row["server"] != expected["server"]
                or row["name"] != expected["name"] or row["server_stale"]
                or row["config_fingerprint"] != server_config_fingerprint(cfg)):
            return "changed"
        if row["tool_stale"]:
            return "stale"
        if row["indexed_at"] != expected["indexed_at"]:
            return "changed"
        return "current"

    def mark_stale(self, server: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE servers SET stale=1 WHERE server=?", (server,))

    def active_servers(self, config: GatewayConfig) -> set[str]:
        return {
            name for name, row in self.get_indexed_servers().items()
            if name in config.servers and config.servers[name].enabled
            and not row["stale"]
            and row["config_fingerprint"] == server_config_fingerprint(config.servers[name])
        }

    def active_tools(self, config: GatewayConfig) -> list[dict[str, Any]]:
        active = self.active_servers(config)
        return [row for row in self.list_all_tools() if row["server"] in active]

    def replace_server_tools(
        self,
        server: str,
        tools: list[dict[str, Any]],
        *,
        server_description: str = "",
        tags: list[str] | None = None,
        config_fingerprint: str | None = None,
    ) -> dict[str, Any]:
        """Atomically replace all indexed tools for one downstream server."""
        now = datetime.now(timezone.utc).isoformat()
        total_bytes = 0
        total_tokens = 0
        rows_to_insert: list[tuple[Any, ...]] = []

        for tool in tools:
            name = str(tool["name"])
            desc = str(tool.get("description") or "")
            schema = tool.get("inputSchema") or {"type": "object", "properties": {}}
            annotations = tool.get("annotations") or {}
            tool_id = f"{server}.{name}"
            schema_bytes, est_tokens = estimate_tool_schema_tokens(name, desc, schema, annotations)
            total_bytes += schema_bytes
            total_tokens += est_tokens
            props = schema.get("properties") if isinstance(schema, dict) else {}
            param_names = " ".join(str(k) for k in props.keys()) if isinstance(props, dict) else ""
            ro = 1 if is_tool_read_only(name, annotations) else 0
            rows_to_insert.append(
                (
                    tool_id,
                    server,
                    name,
                    desc,
                    _first_line(desc),
                    json.dumps(schema, ensure_ascii=False),
                    json.dumps(annotations, ensure_ascii=False),
                    param_names,
                    ro,
                    schema_bytes,
                    est_tokens,
                    now,
                )
            )

        with self._connect() as conn:
            conn.execute("DELETE FROM tools WHERE server = ?", (server,))
            conn.executemany(
                """
                INSERT INTO tools (
                    tool_id, server, name, description, summary,
                    input_schema_json, annotations_json, param_names,
                    read_only, schema_bytes, estimated_tokens, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )
            conn.execute(
                """
                INSERT INTO servers (server, description, tags_json, tool_count, indexed_at, config_fingerprint, stale)
                VALUES (?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(server) DO UPDATE SET
                    description = excluded.description,
                    tags_json = excluded.tags_json,
                    tool_count = excluded.tool_count,
                    indexed_at = excluded.indexed_at,
                    config_fingerprint = excluded.config_fingerprint, stale = 0
                """,
                (server, server_description, json.dumps(tags or [], ensure_ascii=False), len(rows_to_insert), now, config_fingerprint),
            )

        return {
            "server": server,
            "tool_count": len(rows_to_insert),
            "schema_bytes": total_bytes,
            "estimated_tokens": total_tokens,
            "indexed_at": now,
        }

    def remove_server(self, server: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM tools WHERE server = ?", (server,))
            conn.execute("DELETE FROM servers WHERE server = ?", (server,))

    def list_all_tools(self, server: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if server:
                rows = conn.execute(
                    "SELECT * FROM tools WHERE server = ? ORDER BY server, name",
                    (server,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM tools ORDER BY server, name").fetchall()
        return [self._row_to_dict(r) for r in rows]

    def get_tool(self, tool_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tools WHERE tool_id = ?", (tool_id,)).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def get_indexed_servers(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM servers ORDER BY server").fetchall()
        result: dict[str, dict[str, Any]] = {}
        for r in rows:
            result[r["server"]] = {
                "server": r["server"],
                "description": r["description"],
                "tags": json.loads(r["tags_json"] or "[]"),
                "tool_count": int(r["tool_count"]),
                "indexed_at": r["indexed_at"],
                "config_fingerprint": r["config_fingerprint"],
                "stale": bool(r["stale"]),
            }
        return result

    def search_tools(
        self,
        query: str,
        *,
        server: str | None = None,
        limit: int = 8,
        enabled_servers: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Rank cataloged tools using bilingual BM25-weighted field scoring."""
        all_rows = self.list_all_tools(server=server)
        if enabled_servers is not None:
            all_rows = [r for r in all_rows if r["server"] in enabled_servers]
        if not all_rows:
            return []

        srv_meta = self.get_indexed_servers()
        q = (query or "").strip()
        if not q or q == "*":
            return [
                {
                    "tool_id": r["tool_id"],
                    "server": r["server"],
                    "name": r["name"],
                    "summary": r["summary"],
                    "read_only": r["read_only"],
                    "stale": r["stale"],
                    "estimated_tokens": r["estimated_tokens"],
                    "score": 1.0,
                }
                for r in all_rows[:limit]
            ]

        q_lower = q.lower()
        q_tokens = list(dict.fromkeys(tokenize_bilingual(q)))
        if not q_tokens:
            return []

        # Compute document frequency across corpus for IDF weighting
        doc_token_sets: list[set[str]] = []
        field_tokens_list: list[dict[str, set[str]]] = []
        for r in all_rows:
            meta = srv_meta.get(r["server"], {})
            tag_text = " ".join(meta.get("tags") or [])
            srv_desc = str(meta.get("description") or "")
            f_map = {
                "name": set(tokenize_bilingual(r["name"])),
                "server": set(tokenize_bilingual(r["server"] + " " + tag_text + " " + srv_desc)),
                "desc": set(tokenize_bilingual(r["description"])),
                "params": set(tokenize_bilingual(r["param_names"])),
            }
            field_tokens_list.append(f_map)
            combined: set[str] = set()
            for s in f_map.values():
                combined.update(s)
            doc_token_sets.append(combined)

        num_docs = len(all_rows)
        df: dict[str, int] = {}
        for tok in q_tokens:
            df[tok] = sum(1 for dset in doc_token_sets if tok in dset)

        scored: list[tuple[float, dict[str, Any]]] = []
        for r, f_map in zip(all_rows, field_tokens_list):
            score = 0.0
            tid_lower = r["tool_id"].lower()
            name_lower = r["name"].lower()
            desc_lower = r["description"].lower()

            # Strong direct substring/exact boosts
            if q_lower == tid_lower or q_lower == name_lower:
                score += 25.0
            elif q_lower in tid_lower:
                score += 10.0
            elif q_lower in desc_lower:
                score += 4.5

            for tok in q_tokens:
                idf = math.log(1.0 + (num_docs - df[tok] + 0.5) / (df[tok] + 0.5))
                # Bigrams carry stronger signal than single CJK chars
                len_bonus = 1.6 if len(tok) >= 2 else 0.7
                if tok in f_map["name"]:
                    score += 5.0 * idf * len_bonus
                if tok in f_map["server"]:
                    score += 3.0 * idf * len_bonus
                if tok in f_map["desc"]:
                    score += 2.2 * idf * len_bonus
                if tok in f_map["params"]:
                    score += 1.5 * idf * len_bonus

            if score > 0.0:
                scored.append(
                    (
                        round(score, 3),
                        {
                            "tool_id": r["tool_id"],
                            "server": r["server"],
                            "name": r["name"],
                            "summary": r["summary"],
                            "read_only": r["read_only"],
                            "stale": r["stale"],
                            "estimated_tokens": r["estimated_tokens"],
                            "score": round(score, 3),
                        },
                    )
                )

        scored.sort(key=lambda pair: (-pair[0], pair[1]["tool_id"]))
        return [item for _, item in scored[:limit]]

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "tool_id": row["tool_id"],
            "server": row["server"],
            "name": row["name"],
            "description": row["description"],
            "summary": row["summary"],
            "inputSchema": json.loads(row["input_schema_json"]),
            "annotations": json.loads(row["annotations_json"]),
            "param_names": row["param_names"],
            "read_only": bool(row["read_only"]),
            "stale": bool(row["stale"]),
            "schema_bytes": int(row["schema_bytes"]),
            "estimated_tokens": int(row["estimated_tokens"]),
            "indexed_at": row["indexed_at"],
        }
