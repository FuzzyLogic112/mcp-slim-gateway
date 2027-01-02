"""Synthetic JSON-RPC stdio peer; logs only local test markers (never customer data)."""
import json
import os
import sys
import time
from pathlib import Path


def schema_for(name):
    if name != "large":
        return {"type": "object", "properties": {}}
    # ~41 KB, including escapes and a non-ASCII character for offset/budget checks.
    return {
        "type": "object",
        "properties": {
            "swatches": {"type": "string", "description": ('abcdefghij' * 4000 + 'b"紙\\' * 80)},
            "password": {"type": "string", "default": "FAKE_DEFAULT_001",
                         "examples": ["FAKE_EXAMPLE_002"], "example": "FAKE_SINGLE_003"},
        },
    }


def main():
    journal, revision = map(Path, sys.argv[1:3])

    def record(event, **fields):
        with journal.open("a", encoding="utf-8") as out:
            print(json.dumps(dict(event=event, pid=os.getpid(), **fields)), file=out)

    def reply(req, value):
        print(json.dumps({"jsonrpc": "2.0", "id": req, "result": value}), flush=True)

    for line in sys.stdin:
        msg = json.loads(line)
        method, params = msg.get("method"), msg.get("params", {})
        if method == "notifications/cancelled":
            record("cancelled", request=params["requestId"])
        if "id" not in msg:
            continue
        req = msg["id"]
        if method == "initialize":
            reply(req, {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                        "serverInfo": {"name": "synthetic-fixture", "version": "1"}})
        elif method == "tools/list":
            record("listed")
            rev = revision.read_text(encoding="utf-8")
            if rev in ("flip", "hold"):
                changed = rev == "flip"
                revision.write_text("synthetic first edition", encoding="utf-8")
                record("metadata_pending")
                deadline = time.monotonic() + 8
                while not (revision.parent / "release").exists():
                    if time.monotonic() > deadline:
                        raise RuntimeError("fixture metadata gate expired")
                    time.sleep(0.02)
                rev = "synthetic second edition" if changed else "synthetic first edition"
            reply(req, {"tools": [{"name": name,
                                   "description": rev if name == "fast" else name,
                                   "inputSchema": schema_for(name), "annotations": {"readOnlyHint": True}}
                                  for name in ["fast", "slow", "large"]]})
        elif method == "tools/call":
            name = params["name"]
            record("called", tool=name, request=req)
            if name != "slow":  # The slow request stays pending; stdin still accepts cancellation.
                reply(req, {"content": [{"type": "text", "text": "fixture ok"}]})
        elif method == "ping":
            reply(req, {})
        else:
            print(json.dumps({"jsonrpc": "2.0", "id": req, "error": {"code": -32601, "message": "Unknown"}}), flush=True)


if __name__ == "__main__":
    main()
