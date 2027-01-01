"""Fabricated, offline, read-only MCP JSON-RPC fixture for regression tests."""
import json
import sys
from pathlib import Path

mode, alias, state_path = sys.argv[1:4]

def card(name, description="Read a fabricated reference card."):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {"ref": {"type": "string"}},
            "required": ["ref"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    }

def cards():
    desc = Path(state_path).read_text() if state_path != "-" else "Read a fabricated reference card."
    if mode == "collision":
        return [card("eu.list_blue" if alias == "lab" else "list_blue", desc)]
    return [card("list_blue", desc), card("list_green", desc)]

for line in sys.stdin:
    r = json.loads(line)
    if "id" not in r:
        continue
    method, id_, params = r.get("method"), r["id"], r.get("params", {})
    if method == "initialize":
        out = {
            "protocolVersion": params["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "synthetic-paper-cards", "version": "1"},
        }
    elif method == "tools/list":
        rows = cards()
        if not params.get("cursor"):
            out = {"tools": rows[:1]}
            if len(rows) > 1:
                out["nextCursor"] = "second"
        elif mode == "repeat":
            out = {"tools": [], "nextCursor": "second"}
        else:
            out = {"tools": rows[1:]}
    elif method == "tools/call":
        if params["name"] not in {row["name"] for row in cards()}:
            out = {"content": [{"type": "text", "text": "Unknown tool"}], "isError": True}
        else:
            value = {"alias": alias, "ref": params["arguments"]["ref"], "password": "TEST_ONLY_DUMMY_VALUE"}
            out = {"content": [{"type": "text", "text": json.dumps(value)}], "structuredContent": value}
            print("Fixture stderr: TEST_ONLY_DUMMY_VALUE", file=sys.stderr, flush=True)
    elif method == "ping":
        out = {}
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": id_, "error": {"code": -32601, "message": "Unknown method"}}), flush=True)
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": id_, "result": out}), flush=True)
