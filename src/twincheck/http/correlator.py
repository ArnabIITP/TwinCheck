"""Shared stateful HTTP traffic correlator and redaction pipeline.

Transforms recorded or imported HTTP request/response exchanges into validated,
secret-redacted TwinCheck stateful sequences with automatic response-to-request
value correlation across URL paths, query parameters, and JSON request bodies.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence
from urllib.parse import quote_plus, unquote

from .._pointers import escape_pointer_segment
from .._privacy import is_sensitive_key, looks_like_secret_value
from .sequence import _MAX_SEQUENCE_STEPS, validate_sequence

_SUPPORTED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})

_STATIC_ASSET_EXTENSIONS = (
    ".js", ".mjs", ".cjs", ".css", ".map",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp", ".avif",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".mp4", ".webm", ".mp3", ".wav", ".pdf",
)

_STATIC_MIME_PREFIXES = (
    "image/",
    "font/",
    "audio/",
    "video/",
    "text/css",
    "text/javascript",
    "application/javascript",
    "application/x-javascript",
)

_PRIMARY_ID_KEY_RE = re.compile(r"(?:^id$|_id$|Id$|^uuid$|_uuid$|Uuid$)", re.IGNORECASE)
_HANDLE_KEY_RE = re.compile(
    r"(?:^id$|_id$|Id$|^uuid$|_uuid$|Uuid$|^slug$|_slug$|Slug$|"
    r"^cursor$|_cursor$|Cursor$|^ref$|_ref$|Ref$|^reference$|_reference$|"
    r"^code$|_code$|Code$|^handle$|_handle$|Handle$|^etag$|"
    r"_number$|Number$|_no$)",
    re.IGNORECASE,
)

_GENERIC_CONTAINER_KEYS = frozenset({
    "data", "result", "results", "item", "items", "payload", "body",
    "response", "record", "records", "object", "meta", "node", "edges",
})

_IGNORED_SCALAR_VALUES = frozenset({
    "", "ok", "true", "false", "null", "none", "success", "error",
    "default", "active", "inactive", "pending", "open", "closed",
    "admin", "user", "guest", "new", "draft", "public", "private",
    "asc", "desc", "json", "text", "html",
})

_GENERIC_PATH_SEGMENTS = frozenset({"api", "v1", "v2", "v3", "rest", "public", "internal"})
_EXACT_TEMPLATE_RE = re.compile(r"^\{\{[A-Za-z_][A-Za-z0-9_]*\}\}$")

_MAX_CORRELATE_DEPTH = 6
_MAX_CORRELATE_ITEMS = 64
_MAX_BODY_ITEMS = 100
_MAX_BODY_STR_CHARS = 100_000
_MAX_QUERY_VAL_CHARS = 2_000


@dataclass(frozen=True)
class RecordedExchange:
    """One normalized HTTP request/response exchange for correlation."""

    method: str
    path: str
    query: tuple[tuple[str, str], ...] = ()
    request_body: Any = None
    response_status: int | None = None
    response_body: Any = None
    response_headers: Mapping[str, str] = field(default_factory=dict)
    step_name: str | None = None


@dataclass(frozen=True)
class CorrelatedWorkflow:
    """Validated stateful sequence and redaction/correlation metadata."""

    sequence: dict[str, Any]
    captured_variables: tuple[str, ...]
    redacted_query_params: tuple[str, ...]
    skipped_exchanges: int
    truncated_exchanges: int


@dataclass(frozen=True)
class _Candidate:
    step_index: int
    step_name: str
    pointer: str
    preferred_var: str
    raw_value: str | int
    text_value: str
    key_name: str
    depth: int
    is_primary_id: bool
    producer_method: str
    producer_path: str


def normalize_identifier(value: str) -> str:
    """Convert an arbitrary key or name into a valid TwinCheck template identifier."""
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", value).strip("_")
    if not cleaned:
        return "value"
    if cleaned[0].isdigit():
        return f"v_{cleaned}"
    return cleaned


def is_static_asset(path: str, response_mime: str | None = None) -> bool:
    """Return True if a request targets static browser assets (JS, CSS, images, fonts)."""
    lowered_path = path.lower()
    if any(lowered_path.endswith(ext) for ext in _STATIC_ASSET_EXTENSIONS):
        return True
    if response_mime:
        mime_base = response_mime.split(";", 1)[0].strip().lower()
        if any(mime_base.startswith(prefix) for prefix in _STATIC_MIME_PREFIXES):
            return True
    return False


def should_include_path(
    path: str,
    *,
    include_prefixes: Sequence[str] = (),
    exclude_prefixes: Sequence[str] = (),
) -> bool:
    """Return True if `path` passes configured include/exclude prefix filters."""
    if include_prefixes and not any(path.startswith(prefix) for prefix in include_prefixes):
        return False
    if exclude_prefixes and any(path.startswith(prefix) for prefix in exclude_prefixes):
        return False
    return True


def _singularize(segment: str) -> str:
    lower = segment.lower()
    if len(lower) > 3 and lower.endswith("ies"):
        return segment[:-3] + "y"
    if len(lower) > 3 and lower.endswith("s") and not lower.endswith("ss"):
        return segment[:-1]
    return segment


def _preferred_var_name(segments: tuple[str, ...], leaf_key: str) -> str:
    if len(segments) == 1:
        return normalize_identifier(leaf_key)
    if leaf_key.lower() in {"id", "uuid", "slug", "code", "ref", "handle", "cursor"}:
        for ancestor in reversed(segments[:-1]):
            if ancestor.isdigit() or ancestor.lower() in _GENERIC_CONTAINER_KEYS:
                continue
            return normalize_identifier(f"{_singularize(ancestor)}_{leaf_key}")
    return normalize_identifier(leaf_key)


def _is_eligible_scalar(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 0
    if isinstance(value, str):
        if not 1 <= len(value) <= 200:
            return False
        if value.lower() in _IGNORED_SCALAR_VALUES:
            return False
        if any(ch.isspace() or ord(ch) < 0x20 for ch in value):
            return False
        if looks_like_secret_value(value):
            return False
        return True
    return False


def _extract_response_candidates(
    response_body: Any,
    *,
    step_index: int,
    step_name: str,
    producer_method: str,
    producer_path: str,
) -> list[_Candidate]:
    found: list[_Candidate] = []

    def walk(node: Any, segments: tuple[str, ...], depth: int) -> None:
        if depth > _MAX_CORRELATE_DEPTH:
            return
        if isinstance(node, dict):
            for key, item in list(node.items())[:_MAX_CORRELATE_ITEMS]:
                key_str = str(key)
                if is_sensitive_key(key_str):
                    continue
                next_segments = segments + (key_str,)
                if (
                    _HANDLE_KEY_RE.search(key_str)
                    and isinstance(item, (str, int))
                    and not isinstance(item, bool)
                    and _is_eligible_scalar(item)
                ):
                    pointer = "/body/" + "/".join(escape_pointer_segment(seg) for seg in next_segments)
                    found.append(
                        _Candidate(
                            step_index=step_index,
                            step_name=step_name,
                            pointer=pointer,
                            preferred_var=_preferred_var_name(next_segments, key_str),
                            raw_value=item,
                            text_value=str(item),
                            key_name=key_str,
                            depth=depth,
                            is_primary_id=bool(_PRIMARY_ID_KEY_RE.search(key_str)),
                            producer_method=producer_method,
                            producer_path=producer_path,
                        )
                    )
                elif isinstance(item, (dict, list)):
                    walk(item, next_segments, depth + 1)
        elif isinstance(node, list):
            for idx, item in enumerate(node[:16]):
                if isinstance(item, (dict, list)):
                    walk(item, segments + (str(idx),), depth + 1)

    if isinstance(response_body, (dict, list)):
        walk(response_body, (), 0)
    return found


def _candidate_rank(candidate: _Candidate) -> tuple[int, int, str]:
    return (0 if candidate.is_primary_id else 1, candidate.depth, candidate.pointer)


def _sanitize_path_segment(segment: str) -> str:
    cleaned = "".join(ch for ch in segment if ord(ch) >= 0x20)
    return (
        cleaned.replace("#", "%23")
        .replace(" ", "%20")
        .replace("{", "%7B")
        .replace("}", "%7D")
    )


def _encode_query_pair(key: str, value: str) -> str:
    encoded_key = quote_plus(key)
    if _EXACT_TEMPLATE_RE.fullmatch(value):
        return f"{encoded_key}={value}"
    return f"{encoded_key}={quote_plus(value)}"


def correlate_exchanges(
    exchanges: Sequence[RecordedExchange],
    *,
    workflow_name: str = "recorded-workflow",
    step_prefix: str = "step",
    include_prefixes: Sequence[str] = (),
    exclude_prefixes: Sequence[str] = (),
    ignore_static_assets: bool = True,
    redact_all_query: bool = False,
    max_steps: int = _MAX_SEQUENCE_STEPS,
) -> CorrelatedWorkflow:
    """Compile ordered HTTP exchanges into a validated, redacted, correlated sequence."""
    if max_steps < 1 or max_steps > _MAX_SEQUENCE_STEPS:
        raise ValueError(f"max_steps must be between 1 and {_MAX_SEQUENCE_STEPS}")

    steps: list[dict[str, Any]] = []
    step_captures: list[dict[str, str]] = []
    candidates_by_value: dict[str, _Candidate] = {}
    assigned_var_by_candidate_key: dict[tuple[int, str], str] = {}
    used_var_names: set[str] = set()
    used_step_names: set[str] = set()
    redacted_query_params: set[str] = set()
    skipped = 0
    truncated = 0

    def claim_variable(candidate: _Candidate) -> str:
        cache_key = (candidate.step_index, candidate.pointer)
        existing = assigned_var_by_candidate_key.get(cache_key)
        if existing is not None:
            return existing
        base = candidate.preferred_var
        name = base
        suffix = 2
        while name in used_var_names:
            name = f"{base}_{suffix}"
            suffix += 1
        used_var_names.add(name)
        assigned_var_by_candidate_key[cache_key] = name
        step_captures[candidate.step_index][name] = candidate.pointer
        return name

    for exchange in exchanges:
        method = str(exchange.method).upper()
        if method not in _SUPPORTED_METHODS:
            skipped += 1
            continue
        path = exchange.path
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
            skipped += 1
            continue
        response_mime = exchange.response_headers.get("content-type")
        if ignore_static_assets and is_static_asset(path, response_mime):
            skipped += 1
            continue
        if not should_include_path(
            path,
            include_prefixes=include_prefixes,
            exclude_prefixes=exclude_prefixes,
        ):
            skipped += 1
            continue
        if len(steps) >= max_steps:
            truncated += 1
            continue

        step_index = len(steps)
        base_step_name = (
            exchange.step_name.strip()[:60]
            if isinstance(exchange.step_name, str) and exchange.step_name.strip()
            else f"{step_prefix}-{step_index + 1}"
        )
        step_name = base_step_name
        name_counter = 2
        while step_name in used_step_names:
            step_name = f"{base_step_name}-{name_counter}"
            name_counter += 1
        used_step_names.add(step_name)

        used_producers: set[str] = set()

        # 1. Correlate URL path segments against earlier captured handles.
        raw_segments = path.split("/")
        correlated_segments: list[str] = [raw_segments[0]]
        for seg_idx in range(1, len(raw_segments)):
            raw_seg = raw_segments[seg_idx]
            if not raw_seg:
                correlated_segments.append(raw_seg)
                continue
            decoded_seg = unquote(raw_seg)
            prev_seg = raw_segments[seg_idx - 1].lower() if seg_idx > 1 else ""
            cand = candidates_by_value.get(decoded_seg)
            matched_suffix = ""
            if cand is None and decoded_seg.endswith(".json") and len(decoded_seg) > 9:
                stem = decoded_seg[:-5]
                stem_cand = candidates_by_value.get(stem)
                if stem_cand is not None and len(stem) >= 4:
                    cand = stem_cand
                    matched_suffix = ".json"

            if cand is not None:
                allow_match = len(cand.text_value) >= 4 or (
                    cand.is_primary_id
                    and (
                        cand.producer_method in {"POST", "PUT"}
                        or (bool(prev_seg) and prev_seg not in _GENERIC_PATH_SEGMENTS)
                    )
                )
                if allow_match:
                    var_name = claim_variable(cand)
                    used_producers.add(cand.step_name)
                    correlated_segments.append(f"{{{{{var_name}}}}}{matched_suffix}")
                    continue
            correlated_segments.append(_sanitize_path_segment(raw_seg))
        correlated_path = "/".join(correlated_segments)

        # 2. Selectively redact and correlate query parameters.
        query_parts: list[str] = []
        for q_key, q_val in exchange.query:
            key_str = str(q_key)
            val_str = str(q_val)
            if redact_all_query or is_sensitive_key(key_str) or looks_like_secret_value(val_str):
                redacted_query_params.add(key_str)
                query_parts.append(_encode_query_pair(key_str, "<redacted>"))
                continue
            cand = candidates_by_value.get(val_str)
            if cand is not None:
                allow_q_match = len(cand.text_value) >= 4 or (
                    bool(_HANDLE_KEY_RE.search(key_str))
                    or key_str.lower() == cand.key_name.lower()
                )
                if allow_q_match:
                    var_name = claim_variable(cand)
                    used_producers.add(cand.step_name)
                    query_parts.append(_encode_query_pair(key_str, f"{{{{{var_name}}}}}"))
                    continue
            cleaned_val = "".join(ch for ch in val_str if ord(ch) >= 0x20)[:_MAX_QUERY_VAL_CHARS]
            query_parts.append(_encode_query_pair(key_str, cleaned_val))

        request_path = correlated_path + (("?" + "&".join(query_parts)) if query_parts else "")

        # 3. Redact and correlate JSON request body.
        def transform_body(node: Any, parent_key: str | None = None, depth: int = 0) -> Any:
            if depth > 16:
                return "<depth-limit>"
            if isinstance(node, dict):
                out: dict[str, Any] = {}
                for k, v in list(node.items())[:_MAX_BODY_ITEMS]:
                    k_str = str(k)
                    if is_sensitive_key(k_str):
                        out[k_str] = "<redacted>"
                    else:
                        out[k_str] = transform_body(v, parent_key=k_str, depth=depth + 1)
                return out
            if isinstance(node, list):
                return [
                    transform_body(item, parent_key=parent_key, depth=depth + 1)
                    for item in node[:_MAX_BODY_ITEMS]
                ]
            if isinstance(node, bool) or node is None or isinstance(node, float):
                return node
            if isinstance(node, (str, int)):
                if isinstance(node, str) and looks_like_secret_value(node):
                    return "<redacted>"
                text_val = str(node)
                cand = candidates_by_value.get(text_val)
                if cand is not None and type(node) is type(cand.raw_value):
                    key_matches = parent_key is not None and (
                        bool(_HANDLE_KEY_RE.search(parent_key))
                        or parent_key.lower() == cand.key_name.lower()
                    )
                    if len(text_val) >= 4 or key_matches:
                        var_name = claim_variable(cand)
                        used_producers.add(cand.step_name)
                        return f"{{{{{var_name}}}}}"
                if isinstance(node, str) and len(node) > _MAX_BODY_STR_CHARS:
                    return node[:_MAX_BODY_STR_CHARS] + "<truncated>"
                return node
            return node

        step: dict[str, Any] = {
            "name": step_name,
            "method": method,
            "path": request_path,
        }
        if exchange.request_body is not None:
            step["body"] = transform_body(exchange.request_body)
        if used_producers:
            step["depends_on"] = sorted(used_producers)

        steps.append(step)
        step_captures.append({})

        # 4. Index candidate dynamic handles from this step's response for future steps.
        if exchange.response_body is not None:
            new_candidates = _extract_response_candidates(
                exchange.response_body,
                step_index=step_index,
                step_name=step_name,
                producer_method=method,
                producer_path=path,
            )
            step_best: dict[str, _Candidate] = {}
            for cand in new_candidates:
                if cand.text_value in candidates_by_value:
                    # Prefer the earliest producer across steps.
                    continue
                prior = step_best.get(cand.text_value)
                if prior is None or _candidate_rank(cand) < _candidate_rank(prior):
                    step_best[cand.text_value] = cand
            candidates_by_value.update(step_best)

    # Materialize only captures that were actually claimed by downstream steps.
    all_captured: list[str] = []
    for idx, captures in enumerate(step_captures):
        if captures:
            steps[idx]["capture"] = captures
            all_captured.extend(captures.keys())

    if not steps:
        raise ValueError("no eligible HTTP exchanges remained after filtering")
    sequence: dict[str, Any] = {
        "schema_version": 1,
        "name": workflow_name,
        "steps": steps,
    }
    validate_sequence(sequence)
    return CorrelatedWorkflow(
        sequence=sequence,
        captured_variables=tuple(all_captured),
        redacted_query_params=tuple(sorted(redacted_query_params)),
        skipped_exchanges=skipped,
        truncated_exchanges=truncated,
    )
