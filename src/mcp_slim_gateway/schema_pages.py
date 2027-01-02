"""Page a single, already-sanitized schema without cutting JSON before redaction."""
import json
from typing import Any


def schema_page(record: dict[str, Any], offset: int, count: int | None, budget: int) -> dict[str, Any]:
    def fits(value: dict[str, Any]) -> bool:
        return len(json.dumps(value, ensure_ascii=True)) <= budget

    if offset == 0 and count is None and fits(record):
        return record
    text = json.dumps(record["inputSchema"], ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    total = len(text)
    if offset > total:
        return {"error": "schema_offset exceeds schema_total_chars", "schema_total_chars": total}

    def make(end: int) -> dict[str, Any]:
        complete = end == total
        # Do not repeat the (potentially very large) tool description or ID.
        return {
            "found": True,
            "stale": record["stale"],
            "schema_chunk": text[offset:end],
            "schema_total_chars": total,
            "schema_offset": offset,
            "next_offset": None if complete else end,
            "complete": complete,
            "hint": ("Re-index: mcp-slim index. " if record["stale"] else "") +
                    ("" if complete else "Use next_offset as schema_offset."),
        }

    hi = min(total, offset + min(count or budget, budget))
    if fits(page := make(hi)):
        return page
    lo = offset
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(make(mid)):
            lo = mid
        else:
            hi = mid - 1
    if lo == offset:
        return {"error": "max_output_chars too small for a schema page"}
    return make(lo)
