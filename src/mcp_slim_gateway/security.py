"""Local policy enforcement (read-only / allow / deny) and output secret redaction."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .config import DownstreamServerConfig, SecurityConfig

_MUTATING_PREFIXES = (
    "write_",
    "create_",
    "update_",
    "edit_",
    "delete_",
    "remove_",
    "drop_",
    "set_",
    "put_",
    "post_",
    "patch_",
    "sync_",
    "push_",
    "merge_",
    "publish_",
    "send_",
    "exec",
    "run_",
    "install_",
    "uninstall_",
    "apply_",
    "modify_",
    "replace_",
    "truncate_",
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GITHUB_TOKEN", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,}\b")),
    ("GITHUB_PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("OPENAI_OR_SK_KEY", re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_\-]{16,}\b")),
    ("GOOGLE_API_KEY", re.compile(r"\bAIza[0-9A-Za-z_\-]{25,}\b")),
    ("AWS_ACCESS_KEY", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("SLACK_TOKEN", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b")),
    ("PRIVATE_KEY", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z ]*PRIVATE KEY-----")),
    ("BEARER_TOKEN", re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9\-._~+/]{20,}=*")),
    (
        "CREDENTIAL_ASSIGNMENT",
        re.compile(r"(?i)\b((?:api_?key|secret_?key|access_?token|password|passwd|client_?secret)\s*[:=]\s*['\"]?)([^\s'\",;}{]{8,})"),
    ),
)


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    reason: str | None = None


def is_tool_read_only(tool_name: str, annotations: dict[str, Any] | None) -> bool:
    """Determine conservatively whether a tool is read-only."""
    if annotations:
        if "readOnlyHint" in annotations and annotations["readOnlyHint"] is not None:
            return bool(annotations["readOnlyHint"])
        if "read_only_hint" in annotations and annotations["read_only_hint"] is not None:
            return bool(annotations["read_only_hint"])
        if annotations.get("destructiveHint") is True or annotations.get("destructive_hint") is True:
            return False

    lower = tool_name.lower()
    if lower.startswith(_MUTATING_PREFIXES):
        return False
    return lower.startswith(("get_", "list_", "read_", "search_", "find_", "query_", "audit_", "check_", "inspect_", "describe_", "show_", "status"))


def check_tool_policy(
    server_name: str,
    tool_name: str,
    annotations: dict[str, Any] | None,
    server_cfg: DownstreamServerConfig,
    security_cfg: SecurityConfig,
) -> PolicyDecision:
    """Check whether invoking `server_name.tool_name` is permitted under local policy."""
    if not server_cfg.enabled:
        return PolicyDecision(False, f"Server '{server_name}' is disabled in gateway config.")

    if server_cfg.blocked_tools and tool_name in server_cfg.blocked_tools:
        return PolicyDecision(False, f"Tool '{server_name}.{tool_name}' is explicitly listed in blocked_tools.")

    if server_cfg.allowed_tools and tool_name not in server_cfg.allowed_tools:
        return PolicyDecision(
            False,
            f"Tool '{server_name}.{tool_name}' is not in allowed_tools for server '{server_name}'.",
        )

    if security_cfg.global_read_only or server_cfg.read_only:
        if not is_tool_read_only(tool_name, annotations):
            scope = "global_read_only" if security_cfg.global_read_only else f"server '{server_name}' read_only=true"
            return PolicyDecision(
                False,
                f"Blocked by read-only policy ({scope}): '{server_name}.{tool_name}' is not marked read-only.",
            )

    return PolicyDecision(True)


def redact_secrets(text: str) -> tuple[str, list[str]]:
    """Redact detected secrets/tokens from output text and return `(redacted_text, matched_types)`."""
    if not text:
        return text, []

    found: list[str] = []
    out = text
    for label, pattern in _SECRET_PATTERNS:
        if label == "BEARER_TOKEN":
            new_out, count = pattern.subn(r"\1[REDACTED:BEARER_TOKEN]", out)
        elif label == "CREDENTIAL_ASSIGNMENT":
            new_out, count = pattern.subn(r"\1[REDACTED:SECRET]", out)
        else:
            new_out, count = pattern.subn(f"[REDACTED:{label}]", out)
        if count > 0:
            found.append(label)
            out = new_out
    return out, found


def sanitize_output_value(
    value: Any,
    *,
    redact: bool,
    max_chars: int,
) -> tuple[Any, list[str], bool]:
    """Recursively redact strings in structured outputs and enforce max output size."""
    redacted_types: list[str] = []
    truncated = False

    def _walk(obj: Any) -> Any:
        nonlocal truncated
        if isinstance(obj, str):
            text = obj
            if redact:
                text, types = redact_secrets(text)
                for t in types:
                    if t not in redacted_types:
                        redacted_types.append(t)
            if len(text) > max_chars:
                truncated = True
                text = (
                    text[:max_chars]
                    + f"\n... [truncated by mcp-slim-gateway: exceeded max_output_chars={max_chars}]"
                )
            return text
        if isinstance(obj, list):
            return [_walk(item) for item in obj]
        if isinstance(obj, dict):
            return {k: _walk(v) for k, v in obj.items()}
        return obj

    return _walk(value), redacted_types, truncated
