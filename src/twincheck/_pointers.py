"""Unified RFC 6901 JSON Pointer parsing and wildcard matching."""

from __future__ import annotations

import re
from typing import Sequence

_POINTER_ESCAPE_RE = re.compile(r"~(?![01])")


def escape_pointer_segment(segment: str) -> str:
    """Escape a single RFC 6901 JSON Pointer token."""
    return segment.replace("~", "~0").replace("/", "~1")


def decode_pointer_segment(segment: str) -> str:
    """Decode a single RFC 6901 JSON Pointer token."""
    return segment.replace("~1", "/").replace("~0", "~")


def validate_pointer(pointer: str, label: str = "pointer") -> tuple[str, ...]:
    """Validate a non-root RFC 6901 JSON Pointer and return raw segments."""
    if not isinstance(pointer, str) or not pointer.startswith("/") or pointer == "/":
        raise ValueError(f"{label} path {pointer!r} must be a non-root JSON Pointer beginning with '/'")
    if _POINTER_ESCAPE_RE.search(pointer):
        raise ValueError(f"{label} path {pointer!r} contains an invalid JSON Pointer escape")
    return tuple(pointer[1:].split("/"))


def split_decoded_pointer(pointer: str) -> tuple[str, ...]:
    """Split a JSON Pointer into decoded path segments."""
    if not pointer or pointer == "/":
        return ()
    if pointer.startswith("/"):
        return tuple(decode_pointer_segment(part) for part in pointer[1:].split("/"))
    return (decode_pointer_segment(pointer),)


def path_matches_pattern(pattern: str, path: Sequence[str]) -> bool:
    """Return True if a decoded path matches an exact or '*'-wildcard JSON Pointer."""
    if not isinstance(pattern, str) or not pattern.startswith("/") or pattern == "/":
        return False
    pattern_parts = tuple(decode_pointer_segment(item) for item in pattern[1:].split("/"))
    return len(pattern_parts) == len(path) and all(
        expected == "*" or expected == actual for expected, actual in zip(pattern_parts, path)
    )


def pointer_matches_ignored(pointer: str, ignored_paths: Sequence[str]) -> bool:
    """Return True if `pointer` matches any exact, prefix, or wildcard ignore rule."""
    if not pointer or not ignored_paths:
        return False
    path = split_decoded_pointer(pointer)
    if not path:
        return False
    for rule in ignored_paths:
        if not isinstance(rule, str) or not rule.startswith("/") or rule == "/":
            continue
        rule_parts = tuple(decode_pointer_segment(item) for item in rule.rstrip("/")[1:].split("/"))
        if not rule_parts or len(rule_parts) > len(path):
            continue
        if all(expected == "*" or expected == actual for expected, actual in zip(rule_parts, path)):
            return True
    return False
