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
_SENSITIVE_POINTER_SEGMENT = re.compile(r"(?:pass(?:word)?|secret|token|authorization|cookie|session|credential|api[_-]?key)", re.IGNORECASE)

def load_sequence(path: str | Path) -> tuple[dict[str, Any], str]:
    """Load a bounded stateful workflow JSON file and return its byte hash."""
    source_path = Path(path)
    # Read at most the configured limit plus one byte. Checking after read_bytes()
    # would allocate the entire attacker-controlled file before enforcing the cap.
    with source_path.open("rb") as source:
        raw = source.read(_MAX_SEQUENCE_FILE_BYTES + 1)
    if len(raw) > _MAX_SEQUENCE_FILE_BYTES:
        raise ValueError("stateful sequence file exceeds 5 MiB")
    digest = hashlib.sha256(raw).hexdigest()
    def reject_nonstandard_constant(value: str) -> None:
        raise ValueError(f"non-standard JSON constant {value!r}")

    try:
        decoded = json.loads(raw.decode("utf-8"), parse_constant=reject_nonstandard_constant)
    except UnicodeDecodeError as exc:
        raise ValueError("stateful sequence file must be UTF-8 JSON") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid stateful sequence JSON: {exc}") from exc
    except RecursionError as exc:
        raise ValueError("stateful sequence JSON is nested too deeply") from exc
    validate_sequence(decoded)
    return decoded, digest



def _validate_reset_health_contract(health: Any) -> None:
    """Validate a read-only, value-pinned post-reset state assertion contract."""
    if not isinstance(health, dict) or set(health) != {"schema_version", "method", "path", "assertions"}:
        raise ValueError("reset health contract must contain schema_version, method, path, and assertions")
    if type(health.get("schema_version")) is not int or health["schema_version"] != 1:
        raise ValueError("reset health schema_version must be integer 1")
    if health.get("method") != "GET":
        raise ValueError("reset health method must be GET so verification cannot mutate target state")
    path = health.get("path")
    if not isinstance(path, str) or _TEMPLATE_RE.search(path) or "{{" in path or "}}" in path:
        raise ValueError("reset health path must be a string without template expressions")
    _validate_request_path(path, index=0, allow_templates=False)
    assertions = health.get("assertions")
    if not isinstance(assertions, list) or not 1 <= len(assertions) <= 32:
        raise ValueError("reset health assertions must contain between 1 and 32 checks")
    seen_pointers: set[str] = set()
    for index, assertion in enumerate(assertions, start=1):
        if not isinstance(assertion, dict) or set(assertion) != {"pointer", "equals"}:
            raise ValueError(f"reset health assertion {index} must contain only pointer and equals")
        pointer = assertion.get("pointer")
        if not isinstance(pointer, str) or not pointer.startswith("/") or pointer == "/" or re.search(r"~(?![01])", pointer):
            raise ValueError(f"reset health assertion {index} must use a valid non-root JSON Pointer")
        if pointer in seen_pointers:
            raise ValueError(f"duplicate reset health assertion pointer {pointer!r}")
        seen_pointers.add(pointer)
        expected = assertion.get("equals")
        if isinstance(expected, (dict, list)) or not (expected is None or type(expected) in {str, int, float, bool}):
            raise ValueError(f"reset health assertion {index} equals value must be a scalar JSON value")
        try:
            json.dumps(expected, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"reset health assertion {index} equals value must be valid JSON") from exc



def validate_sequence(sequence: Any) -> None:
    """Strictly validate a stateful HTTP workflow and its optional metadata."""
    if not isinstance(sequence, dict):
        raise ValueError("stateful sequence must be a JSON object")
    allowed_root = {"schema_version", "name", "steps", "health"}
    unknown = set(sequence) - allowed_root
    if unknown:
        raise ValueError(f"unknown stateful sequence key(s): {', '.join(sorted(unknown))}")
    version = sequence.get("schema_version", 1)
    if type(version) is not int or version != 1:
        raise ValueError("stateful sequence schema_version must be integer 1")
    name = sequence.get("name", "unnamed-sequence")
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        raise ValueError("stateful sequence name must be a non-empty string of at most 120 characters")
    steps = sequence.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("stateful sequence must contain at least one step")
    if len(steps) > _MAX_SEQUENCE_STEPS:
        raise ValueError(f"stateful sequence may contain at most {_MAX_SEQUENCE_STEPS} steps")
    total_body_bytes = 0
    seen_step_names: set[str] = set()
    explicitly_named_steps: set[str] = set()
    for index, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            raise ValueError(f"sequence step {index} must be an object")
        unknown_step_keys = set(step) - {"name", "method", "path", "body", "capture", "depends_on"}
        if unknown_step_keys:
            raise ValueError(f"unknown key(s) in sequence step {index}: {', '.join(sorted(unknown_step_keys))}")
        step_name = step.get("name", f"step-{index}")
        if not isinstance(step_name, str) or not step_name.strip() or len(step_name) > 120:
            raise ValueError(f"sequence step {index} name must be a non-empty string")
        if step_name in seen_step_names:
            raise ValueError(f"duplicate sequence step name {step_name!r}")
        dependencies = step.get("depends_on", [])
        if not isinstance(dependencies, list) or len(dependencies) > _MAX_SEQUENCE_STEPS:
            raise ValueError(f"sequence step {index} depends_on must be a bounded array of earlier step names")
        if any(not isinstance(dependency, str) for dependency in dependencies):
            raise ValueError(f"sequence step {index} has an invalid dependency name")
        if len(set(dependencies)) != len(dependencies):
            raise ValueError(f"sequence step {index} depends_on contains duplicate names")
        for dependency in dependencies:
            if not dependency.strip() or len(dependency) > 120:
                raise ValueError(f"sequence step {index} has an invalid dependency name")
            if dependency not in seen_step_names or dependency not in explicitly_named_steps:
                raise ValueError(f"sequence step {index} dependency {dependency!r} must name an explicitly named earlier step")
        if "name" in step:
            explicitly_named_steps.add(step_name)
        seen_step_names.add(step_name)
        method = step.get("method")
        if not isinstance(method, str) or method.upper() not in _ALLOWED_METHODS:
            raise ValueError(f"sequence step {index} method must be one of {', '.join(sorted(_ALLOWED_METHODS))}")
        if not isinstance(step.get("path"), str):
            raise ValueError(f"sequence step {index} path must be a string")
        _validate_request_path(step["path"], index=index, allow_templates=True)
        if "body" in step:
            try:
                body_text = json.dumps(step["body"], ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            except (TypeError, ValueError, RecursionError) as exc:
                raise ValueError(f"sequence step {index} body must be valid JSON data") from exc
            total_body_bytes += len(body_text.encode("utf-8"))
            if len(body_text.encode("utf-8")) > 1 * 1024 * 1024:
                raise ValueError(f"sequence step {index} body exceeds 1 MiB")
        captures = step.get("capture", {})
        if not isinstance(captures, dict):
            raise ValueError(f"sequence step {index} capture must be an object mapping names to JSON Pointers")
        for variable, pointer in captures.items():
            if not isinstance(variable, str) or not _NAME_RE.fullmatch(variable):
                raise ValueError(f"sequence step {index} has invalid capture variable name {variable!r}")
            if not isinstance(pointer, str) or not pointer.startswith("/") or pointer == "/":
                raise ValueError(f"capture {variable!r} in step {index} must use a non-root JSON Pointer")
            if re.search(r"~(?![01])", pointer):
                raise ValueError(f"capture {variable!r} in step {index} has invalid JSON Pointer escaping")
    if total_body_bytes > _MAX_SEQUENCE_BODY_BYTES:
        raise ValueError("combined sequence request bodies exceed 10 MiB")
    if "health" in sequence:
        _validate_reset_health_contract(sequence["health"])



def _validate_request_path(path: str, *, index: int, allow_templates: bool) -> None:
    if not path.startswith("/") or path.startswith("//") or "#" in path:
        raise ValueError(f"sequence step {index} path must begin with one slash and must not contain a fragment")
    scrubbed = _TEMPLATE_RE.sub("placeholder", path) if allow_templates else path
    if any(ord(character) < 0x20 or character == " " for character in scrubbed):
        raise ValueError(f"sequence step {index} path must percent-encode spaces and contain no control characters")
    parsed = urlsplit(scrubbed)
    if parsed.scheme or parsed.netloc:
        raise ValueError(f"sequence step {index} path cannot contain a URL scheme or host")
    # Unclosed or malformed double-brace expressions are almost always typos.
    if "{{" in path or "}}" in path:
        if allow_templates and not _TEMPLATE_RE.search(path):
            raise ValueError(f"sequence step {index} path has an invalid template expression")



def _decode_pointer_segment(segment: str) -> str:
    return segment.replace("~1", "/").replace("~0", "~")



def _resolve_pointer(document: Any, pointer: str) -> Any:
    current = document
    for raw_segment in pointer[1:].split("/"):
        segment = _decode_pointer_segment(raw_segment)
        if isinstance(current, dict):
            if segment not in current:
                raise ValueError("JSON Pointer path does not exist")
            current = current[segment]
        elif isinstance(current, list):
            if segment == "0":
                position = 0
            elif not segment or segment.startswith("0") or not segment.isascii() or not segment.isdigit():
                raise ValueError("JSON Pointer array index is invalid")
            else:
                position = int(segment)
            if position >= len(current):
                raise ValueError("JSON Pointer array index is out of range")
            current = current[position]
        else:
            raise ValueError("JSON Pointer traverses a scalar value")
    if isinstance(current, (dict, list)):
        raise ValueError("capture value must be a scalar JSON value")
    return current


