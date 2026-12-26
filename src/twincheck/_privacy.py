"""Unified sensitive-key detection and value-level secret scrubbing."""

from __future__ import annotations

import re
from typing import Any

from ._pointers import escape_pointer_segment

SENSITIVE_KEY_RE = re.compile(
    r"(?:pass(?:word)?|passwd|secret|token|authorization|cookie|session|credential|api[_-]?key|private[_-]?key|access[_-]?key|client[_-]?secret)",
    re.IGNORECASE,
)

_SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # JSON Web Tokens (header.payload.signature)
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    # Authorization header values echoed inside payloads
    re.compile(r"(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{12,}\b"),
    # GitHub personal/OAuth/fine-grained tokens
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    # AWS access key IDs
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # Common provider API keys (OpenAI/Anthropic/Google)
    re.compile(r"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{35})\b"),
    # PEM private keys
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
)


def is_sensitive_key(name: str) -> bool:
    """Return True if a field name looks like it could hold credentials or secrets."""
    return bool(SENSITIVE_KEY_RE.search(str(name)))


def looks_like_secret_value(value: str) -> bool:
    """Return True if a string contains a recognized credential or secret pattern."""
    if not value or len(value) < 12:
        return False
    return any(pattern.search(value) for pattern in _SECRET_VALUE_PATTERNS)


def pointer_has_sensitive_segment(pointer: str) -> bool:
    """Return True if any decoded segment of a JSON Pointer looks secret-bearing."""
    if not pointer:
        return False
    for segment in pointer.split("/"):
        if not segment:
            continue
        decoded = segment.replace("~1", "/").replace("~0", "~")
        if is_sensitive_key(decoded):
            return True
    return False


def escape_sensitive_segment(segment: str) -> str:
    """Escape a JSON Pointer token while replacing sensitive-looking names."""
    if is_sensitive_key(segment):
        return "<redacted-key>"
    return escape_pointer_segment(segment)


def sanitize_pointer(pointer: str) -> str:
    """Redact sensitive key names in a JSON Pointer used for display."""
    if not pointer.startswith("/"):
        return pointer
    segments = pointer[1:].split("/")
    return "/" + "/".join(
        "<redacted-key>" if is_sensitive_key(segment.replace("~1", "/").replace("~0", "~")) else segment
        for segment in segments
    )


def redact_sensitive_data(
    value: Any,
    *,
    depth: int = 0,
    max_depth: int = 8,
    max_items: int = 100,
    max_str_chars: int = 2000,
    truncate_suffix: str = "<truncated>",
    scrub_values: bool = True,
) -> Any:
    """Recursively redact sensitive keys and recognized secret values with strict bounds."""
    if depth >= max_depth:
        return "<depth-limit>"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in list(value.items())[:max_items]:
            key_str = str(key)
            if is_sensitive_key(key_str):
                result[key_str] = "<redacted>"
            else:
                result[key_str] = redact_sensitive_data(
                    item,
                    depth=depth + 1,
                    max_depth=max_depth,
                    max_items=max_items,
                    max_str_chars=max_str_chars,
                    truncate_suffix=truncate_suffix,
                    scrub_values=scrub_values,
                )
        return result
    if isinstance(value, list):
        return [
            redact_sensitive_data(
                item,
                depth=depth + 1,
                max_depth=max_depth,
                max_items=max_items,
                max_str_chars=max_str_chars,
                truncate_suffix=truncate_suffix,
                scrub_values=scrub_values,
            )
            for item in value[:max_items]
        ]
    if isinstance(value, str):
        if scrub_values and looks_like_secret_value(value):
            return "<redacted>"
        if len(value) > max_str_chars:
            return value[:max_str_chars] + truncate_suffix
        return value
    if value is None or isinstance(value, (int, float, bool)):
        return value
    rendered = str(value)
    if scrub_values and looks_like_secret_value(rendered):
        return "<redacted>"
    return rendered[:max_str_chars]
