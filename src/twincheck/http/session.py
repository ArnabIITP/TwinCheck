"""Implementation modules for validated stateful HTTP workflows."""
from __future__ import annotations
import hashlib
import json
import re
import time
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import quote, urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, build_opener
from .. import __version__
from ..compare import CompareOptions, _behavior_signature, difference_kinds
from ..contract import CompatibilityContract, OutputContract
from ..http_engine import HttpTarget, _NoRedirectHandler, _read_response, parse_request_headers, validate_local_base_url
from ..report import REPORT_SCHEMA_VERSION
from ..runner import Observation
_MAX_SEQUENCE_FILE_BYTES = 5 * 1024 * 1024
_MAX_SEQUENCE_STEPS = 25
_MAX_SEQUENCE_BODY_BYTES = 10 * 1024 * 1024
_MAX_SEQUENCE_REPEAT = 5
_ALLOWED_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TEMPLATE_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}")
_PLACEHOLDER_SENTINEL = "\u0000TWINCHECK_TEMPLATE_"
from .._pointers import pointer_matches_ignored
from .._privacy import (
    SENSITIVE_KEY_RE as _SENSITIVE_POINTER_SEGMENT,
    escape_sensitive_segment as _pointer_escape,
    sanitize_pointer as _sanitize_pointer,
)
from .sequence import _TEMPLATE_RE, _PLACEHOLDER_SENTINEL, _decode_pointer_segment

def _render_value(value: Any, variables: Mapping[str, Any], *, encode_for_path: bool = False) -> Any:
    if isinstance(value, dict):
        return {key: _render_value(item, variables, encode_for_path=False) for key, item in value.items()}
    if isinstance(value, list):
        return [_render_value(item, variables, encode_for_path=False) for item in value]
    if not isinstance(value, str):
        return value

    matches = list(_TEMPLATE_RE.finditer(value))
    if not matches:
        return value
    if len(matches) == 1 and matches[0].span() == (0, len(value)):
        variable = matches[0].group(1)
        if variable not in variables:
            raise ValueError(f"template variable {variable!r} has not been captured by an earlier step")
        captured = variables[variable]
        if encode_for_path:
            return quote(str(captured), safe="")
        return captured

    result = value
    # Replace from right to left so string offsets remain valid.
    for match in reversed(matches):
        variable = match.group(1)
        if variable not in variables:
            raise ValueError(f"template variable {variable!r} has not been captured by an earlier step")
        captured = variables[variable]
        if isinstance(captured, (dict, list)):
            raise ValueError(f"template variable {variable!r} is not scalar")
        replacement = str(captured)
        if encode_for_path:
            replacement = quote(replacement, safe="")
        result = result[:match.start()] + replacement + result[match.end():]
    return result



def _body_text(step: Mapping[str, Any], variables: Mapping[str, Any]) -> str | None:
    if "body" not in step:
        return None
    rendered = _render_value(step["body"], variables)
    try:
        return json.dumps(rendered, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"step {step.get('name', '<unnamed>')} rendered body is not valid JSON") from exc



def _safe_path(path: str) -> str:
    parsed = urlsplit(path)
    return parsed.path + ("?<query-redacted>" if parsed.query else "")



def _make_session_opener():
    # Cookie jars are deliberately separate for reference and candidate and reset
    # for each repeated sequence. Proxy environment variables and redirects stay off.
    return build_opener(ProxyHandler({}), _NoRedirectHandler(), HTTPCookieProcessor(CookieJar()))


def _is_ignored_pointer(pointer: str, ignored_paths: Sequence[str]) -> bool:
    """Return True when `pointer` matches any exact, prefix, or wildcard ignore rule."""
    return pointer_matches_ignored(pointer, ignored_paths)


