"""Local policy enforcement (read-only / allow / deny) and output secret redaction."""

from __future__ import annotations

import json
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
        re.compile(r"(?i)\b((?:api_?key|secret_?key|access_?token|password|passwd|client_?secret)['\"]?\s*[:=]\s*['\"]?)([^\s'\",;}{]+)"),
    ),
)


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    reason: str | None = None


def is_tool_read_only(tool_name: str, annotations: dict[str, Any] | None) -> bool:
    """Determine conservatively whether a tool is read-only."""
    if tool_name.lower().startswith(_MUTATING_PREFIXES) or not annotations:
        return False
    if any(annotations.get(k) is True for k in ("destructiveHint", "destructive_hint")):
        return False
    flags = [annotations[k] for k in ("readOnlyHint", "read_only_hint") if k in annotations]
    return bool(flags) and all(flag is True for flag in flags)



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

    if server_cfg.allowed_tools is not None and tool_name not in server_cfg.allowed_tools:
        return PolicyDecision(
            False,
            f"Tool '{server_name}.{tool_name}' is not in allowed_tools for server '{server_name}'.",
        )

    if security_cfg.global_read_only or server_cfg.read_only:
        if server_cfg.allowed_tools is None or tool_name not in server_cfg.allowed_tools or not is_tool_read_only(tool_name, annotations):
            scope = "global_read_only" if security_cfg.global_read_only else f"server '{server_name}' read_only=true"
            return PolicyDecision(
                False,
                f"Blocked by read-only policy ({scope}): '{server_name}.{tool_name}' must be explicitly allow-listed and have consistent read-only metadata.",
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


_SECRET_FIELDS = {
    "password", "passwd", "apikey", "secretkey", "accesstoken", "refreshtoken",
    "clientsecret", "privatekey", "authorization", "credential", "credentials",
    "secret", "token", "awssecretaccesskey", "sessiontoken",
}


def _is_secret_field(key: str) -> bool:
    normalized = re.sub(r"[^A-Za-z0-9]", "", key).lower()
    return normalized in _SECRET_FIELDS or any(normalized.endswith(suffix) for suffix in ("apikey", "accesstoken", "refreshtoken", "secretkey", "clientsecret", "password", "privatekey"))


def sanitize_output_value(
    value: Any,
    *,
    redact: bool,
    max_chars: int | None,
    metadata: bool = False,
    known_secrets: tuple[str, ...] = (),
) -> tuple[Any, list[str], bool]:
    """Sanitize every JSON leaf and key, then bound the whole serialized result.

    Never return partial JSON values that could be mistaken for successful results.
    """
    redacted_types: list[str] = []

    def note(types: list[str]) -> None:
        for label in types:
            if label not in redacted_types:
                redacted_types.append(label)

    def clean(text: str) -> str:
        if not redact:
            return text
        for secret in known_secrets:
            if secret and secret in text:
                text = text.replace(secret, "[REDACTED:CONFIGURED]")
                note(["CONFIGURED_CREDENTIAL"])
        text, types = redact_secrets(text)
        note(types)
        return text

    def _walk(obj: Any, depth: int = 0, in_schema: bool = False, sensitive_schema: bool = False) -> Any:
        if depth > 100:
            return "[omitted: nesting limit]"
        if isinstance(obj, str):
            # MCP typically duplicates structured output in a JSON text content item.
            if redact and obj.lstrip().startswith(("{", "[")):
                try:
                    decoded = json.loads(obj)
                except (ValueError, RecursionError):
                    pass
                else:
                    if isinstance(decoded, (dict, list)):
                        return json.dumps(_walk(decoded, depth + 1), ensure_ascii=False)
            return clean(obj)
        if isinstance(obj, list):
            return [_walk(item, depth + 1, in_schema, sensitive_schema) for item in obj]
        if isinstance(obj, dict):
            result: dict[str, Any] = {}
            for key, val in obj.items():
                safe_key = clean(str(key))
                is_schema = in_schema or (metadata and key in ("inputSchema", "outputSchema"))
                if redact and in_schema and sensitive_schema and key in ("default", "example", "examples", "enum", "const"):
                    note(["STRUCTURED_CREDENTIAL"])
                    # Omit sensitive samples/constraints visibly, not as usable defaults.
                    safe_val = "[REDACTED:SECRET]"
                elif in_schema and key in ("default", "example", "examples", "enum", "const"):
                    # These contain sample *data*, not schema declarations. Walk them
                    # as ordinary values so nested credential fields are not mistaken
                    # for schema property definitions.
                    safe_val = _walk(val, depth + 1)
                elif redact and not is_schema and _is_secret_field(str(key)):
                    note(["STRUCTURED_CREDENTIAL"])
                    safe_val = "[REDACTED:SECRET]"
                else:
                    sensitive = sensitive_schema or (in_schema and _is_secret_field(str(key)))
                    safe_val = _walk(val, depth + 1, is_schema, sensitive)
                if safe_key != key:
                    # Don't overwrite unrelated keys or expose the original.
                    suffix = 1
                    base = safe_key
                    while safe_key in result or safe_key in obj:
                        safe_key = f"{base}_{suffix}"
                        suffix += 1
                result[safe_key] = safe_val
            return result
        return obj

    sanitized = _walk(value)
    if max_chars is not None and len(json.dumps(sanitized, ensure_ascii=True)) > max_chars:
        # Explicitly omit rather than truncate into an invalid or misleading schema.
        marker = {"output_truncated": True, "message": "Result omitted: max_output_chars exceeded."}
        if len(json.dumps(marker)) > max_chars:
            marker = {}
        return marker, redacted_types, True
    return sanitized, redacted_types, False
