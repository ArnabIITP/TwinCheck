"""Import OpenAPI 3.x descriptions and HAR traffic into reviewable TwinCheck files.

Imports are local and offline. HAR cookies, authorization headers, secret-bearing
query parameters, and common secret-bearing JSON fields/values are redacted by default.
"""
from __future__ import annotations

import importlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import parse_qsl, urlsplit

from ._pointers import escape_pointer_segment
from ._privacy import is_sensitive_key
from .contract import contract_from_dict
from .http.correlator import RecordedExchange, correlate_exchanges, normalize_identifier
from .http.sequence import _MAX_SEQUENCE_STEPS, validate_sequence
from .schema import generate_schema_inputs

_MAX_IMPORT_BYTES = 20 * 1024 * 1024
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_ID_KEY = re.compile(r"(?:^id$|_id$|Id$|^uuid$|_uuid$|Uuid$)", re.IGNORECASE)
_PATH_PARAM_RE = re.compile(r"\{([^{}]+)\}")
_MAX_SCHEMA_DEPTH = 5


def _read_document(path: str | Path, *, label: str) -> Any:
    source = Path(path)
    with source.open("rb") as handle:
        raw = handle.read(_MAX_IMPORT_BYTES + 1)
    if len(raw) > _MAX_IMPORT_BYTES:
        raise ValueError(f"{label} exceeds the 20 MiB import limit")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as json_error:
        try:
            yaml: Any = importlib.import_module("yaml")
        except ImportError as exc:
            raise ValueError(
                f"{label} is not valid UTF-8 JSON; YAML requires the optional openapi extra"
            ) from exc
        try:
            return yaml.safe_load(raw.decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"invalid {label} YAML: {exc}") from json_error


def _write_json(path: str | Path, data: Any) -> Path:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return destination


def _resolve_ref(document: dict[str, Any], value: Any) -> Any:
    if not isinstance(value, dict) or "$ref" not in value:
        return value
    reference = value["$ref"]
    if not isinstance(reference, str) or not reference.startswith("#/"):
        raise ValueError(f"only local OpenAPI references are supported, got {reference!r}")
    node: Any = document
    for segment in reference[2:].split("/"):
        key = segment.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, dict) or key not in node:
            raise ValueError(f"unresolved OpenAPI reference {reference!r}")
        node = node[key]
    if not isinstance(node, dict):
        raise ValueError(f"OpenAPI reference {reference!r} does not resolve to an object")
    return node


def _resolve_schema(
    document: dict[str, Any],
    schema: Any,
    *,
    seen_refs: frozenset[str] = frozenset(),
    depth: int = 0,
) -> dict[str, Any] | None:
    """Resolve local $ref pointers and merge allOf sub-schemas safely."""
    if depth > _MAX_SCHEMA_DEPTH + 2 or not isinstance(schema, dict):
        return None
    current: dict[str, Any] = schema
    if "$ref" in current:
        ref = current["$ref"]
        if not isinstance(ref, str) or ref in seen_refs:
            return None
        resolved = _resolve_ref(document, current)
        return _resolve_schema(document, resolved, seen_refs=seen_refs | {ref}, depth=depth + 1)

    if isinstance(current.get("allOf"), list):
        merged_props: dict[str, Any] = {}
        merged_required: list[str] = []
        merged: dict[str, Any] = {k: v for k, v in current.items() if k != "allOf"}
        for branch in current["allOf"]:
            sub = _resolve_schema(document, branch, seen_refs=seen_refs, depth=depth + 1)
            if not isinstance(sub, dict):
                continue
            if isinstance(sub.get("properties"), dict):
                merged_props.update(sub["properties"])
            if isinstance(sub.get("required"), list):
                for item in sub["required"]:
                    if isinstance(item, str) and item not in merged_required:
                        merged_required.append(item)
            for key, val in sub.items():
                if key not in {"properties", "required"} and key not in merged:
                    merged[key] = val
        if isinstance(current.get("properties"), dict):
            merged_props.update(current["properties"])
        if isinstance(current.get("required"), list):
            for item in current["required"]:
                if isinstance(item, str) and item not in merged_required:
                    merged_required.append(item)
        if merged_props:
            merged["properties"] = merged_props
            merged.setdefault("type", "object")
        if merged_required:
            merged["required"] = merged_required
        return merged

    return current


def _rewrite_component_refs(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: (
                child.replace("#/components/schemas/", "#/$defs/")
                if key == "$ref" and isinstance(child, str)
                else _rewrite_component_refs(child)
            )
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [_rewrite_component_refs(item) for item in value]
    return value


def _json_schema_for_request(
    document: dict[str, Any],
    operation: dict[str, Any],
) -> dict[str, Any] | None:
    body = _resolve_ref(document, operation.get("requestBody"))
    if not isinstance(body, dict):
        return None
    content = body.get("content", {})
    if not isinstance(content, dict):
        return None
    media = content.get("application/json") or content.get("application/*+json")
    if not isinstance(media, dict):
        media = next(
            (v for k, v in content.items() if k.endswith("+json") and isinstance(v, dict)),
            None,
        )
    if not isinstance(media, dict):
        return None
    schema = media.get("schema")
    if not isinstance(schema, dict):
        return None
    # Keep local references resolvable by placing components under $defs.
    components = document.get("components", {})
    defs = components.get("schemas", {}) if isinstance(components, dict) else {}
    result = dict(schema)
    if defs:
        result = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$defs": defs,
            **result,
        }
    rewritten = _rewrite_component_refs(result)
    return rewritten if isinstance(rewritten, dict) else None


def _success_response_schema(
    document: dict[str, Any],
    operation: dict[str, Any],
) -> dict[str, Any] | None:
    responses = operation.get("responses", {})
    if not isinstance(responses, dict):
        return None
    for status in sorted(responses, key=lambda item: (not str(item).startswith("2"), str(item))):
        if not str(status).startswith("2"):
            continue
        response = _resolve_ref(document, responses[status])
        if not isinstance(response, dict):
            continue
        content = response.get("content", {})
        if not isinstance(content, dict):
            continue
        media = content.get("application/json") or next(
            (
                v
                for k, v in content.items()
                if (k == "application/*+json" or k.endswith("+json")) and isinstance(v, dict)
            ),
            None,
        )
        if isinstance(media, dict):
            schema = media.get("schema")
            if isinstance(schema, dict):
                return _resolve_schema(document, schema)
    return None


def _normal_name(value: str) -> str:
    return normalize_identifier(value)


def _camel_to_snake(value: str) -> str:
    step1 = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    return normalize_identifier(step1).lower()


def _singularize_segment(segment: str) -> str:
    lower = segment.lower()
    if len(lower) > 3 and lower.endswith("ies"):
        return lower[:-3] + "y"
    if len(lower) > 3 and lower.endswith("s") and not lower.endswith("ss"):
        return lower[:-1]
    return lower


@dataclass(frozen=True)
class _SchemaCapture:
    raw_name: str
    norm_name: str
    snake_name: str
    pointer: str
    depth: int


def _extract_schema_captures(
    document: dict[str, Any],
    schema: dict[str, Any] | None,
) -> list[_SchemaCapture]:
    """Discover scalar ID/UUID fields in a response schema (top-level or nested)."""
    found: list[_SchemaCapture] = []

    def walk(node: dict[str, Any] | None, segments: tuple[str, ...], depth: int) -> None:
        if node is None or depth > 4:
            return
        resolved = _resolve_schema(document, node)
        if not isinstance(resolved, dict):
            return
        props = resolved.get("properties")
        if not isinstance(props, dict):
            return
        for prop_name, prop_schema_raw in props.items():
            prop_str = str(prop_name)
            if is_sensitive_key(prop_str):
                continue
            prop_schema = _resolve_schema(document, prop_schema_raw)
            if not isinstance(prop_schema, dict):
                continue
            next_segments = segments + (prop_str,)
            prop_type = prop_schema.get("type")
            if isinstance(prop_type, list):
                non_null = [t for t in prop_type if t != "null"]
                prop_type = non_null[0] if non_null else None
            is_scalar = (
                prop_type in {"string", "integer", None}
                and "properties" not in prop_schema
                and prop_type != "array"
            )
            if is_scalar and _ID_KEY.search(prop_str):
                pointer = "/body/" + "/".join(escape_pointer_segment(seg) for seg in next_segments)
                found.append(
                    _SchemaCapture(
                        raw_name=prop_str,
                        norm_name=_normal_name(prop_str),
                        snake_name=_camel_to_snake(prop_str),
                        pointer=pointer,
                        depth=depth,
                    )
                )
            elif prop_type == "object" or isinstance(prop_schema.get("properties"), dict):
                walk(prop_schema, next_segments, depth + 1)

    walk(schema, (), 0)
    found.sort(key=lambda item: (item.depth, item.pointer))
    return found


def _extract_schema_value_rules(
    document: dict[str, Any],
    schema: dict[str, Any] | None,
) -> dict[str, dict[str, str]]:
    """Derive TwinCheck v2 stdout.value_rules from OpenAPI response schema formats/patterns."""
    rules: dict[str, dict[str, str]] = {}

    def walk(
        node: dict[str, Any] | None,
        segments: tuple[str, ...],
        leaf_key: str | None,
        depth: int,
    ) -> None:
        if node is None or depth > _MAX_SCHEMA_DEPTH:
            return
        resolved = _resolve_schema(document, node)
        if not isinstance(resolved, dict):
            return
        prop_type = resolved.get("type")
        if isinstance(prop_type, list):
            non_null = [t for t in prop_type if t != "null"]
            prop_type = non_null[0] if non_null else None

        if isinstance(resolved.get("properties"), dict):
            for prop_name, prop_schema in resolved["properties"].items():
                prop_str = str(prop_name)
                if is_sensitive_key(prop_str):
                    continue
                walk(
                    prop_schema if isinstance(prop_schema, dict) else None,
                    segments + (escape_pointer_segment(prop_str),),
                    prop_str,
                    depth + 1,
                )
            return

        if prop_type == "array" and isinstance(resolved.get("items"), dict):
            walk(resolved["items"], segments + ("*",), leaf_key, depth + 1)
            return

        if len(segments) <= 1:
            return
        pointer = "/" + "/".join(segments)
        fmt = resolved.get("format")
        if fmt == "uuid":
            rules[pointer] = {"type": "uuid"}
            return
        if fmt in {"date-time", "date"}:
            rules[pointer] = {"type": "iso8601"}
            return
        pattern = resolved.get("pattern")
        if (
            isinstance(pattern, str)
            and 1 <= len(pattern) <= 128
            and prop_type in {None, "string"}
        ):
            try:
                re.compile(pattern)
            except re.error:
                pass
            else:
                rules[pointer] = {"type": "regex", "pattern": pattern}
                return
        if (
            resolved.get("readOnly") is True
            and prop_type == "integer"
            and leaf_key is not None
            and _ID_KEY.search(leaf_key)
        ):
            rules[pointer] = {"type": "integer"}

    walk(schema, ("body",), None, 0)
    return rules


@dataclass(frozen=True)
class _OpenApiOp:
    spec_index: int
    path_template: str
    method: str
    operation_id: str
    summary: str
    params: tuple[str, ...]
    request_schema: dict[str, Any] | None
    schema_path: Path | None
    sample_body: Any
    response_schema: dict[str, Any] | None
    response_captures: tuple[_SchemaCapture, ...]


@dataclass(frozen=True)
class _CapturedBinding:
    variable: str
    step_name: str
    snake_name: str
    producer_method: str
    producer_path: str


def _lifecycle_priority(op: _OpenApiOp) -> tuple[int, int, int]:
    method_order = {
        "POST": 0,
        "GET": 1 if not op.params else 2,
        "PUT": 3,
        "PATCH": 4,
        "DELETE": 5,
    }
    return (method_order.get(op.method, 6), len(op.params), op.spec_index)


def _resolve_param_binding(
    param: str,
    path_template: str,
    bindings: Sequence[_CapturedBinding],
) -> _CapturedBinding | None:
    norm = _normal_name(param)
    snake = _camel_to_snake(param)

    # 1. Exact normalized variable match.
    for binding in bindings:
        if binding.variable == norm:
            return binding
    # 2. Snake/camel equivalent match (e.g. item_id <-> itemId).
    for binding in bindings:
        if binding.snake_name == snake:
            return binding
    # 3. Resource-contextual match: e.g. GET /items/{itemId} uses id captured by POST /items.
    token = "{" + param + "}"
    prefix = path_template.split(token, 1)[0].rstrip("/")
    parent_segment = prefix.rsplit("/", 1)[-1] if prefix else ""
    singular_parent = _singularize_segment(parent_segment) if parent_segment else ""

    for binding in bindings:
        if binding.snake_name not in {"id", "uuid"}:
            continue
        producer_prefix = binding.producer_path.rstrip("/")
        if prefix and producer_prefix == prefix:
            return binding
        if singular_parent and (
            snake == f"{singular_parent}_id"
            or snake == f"{singular_parent}_uuid"
            or snake == "id"
        ):
            if producer_prefix.endswith("/" + parent_segment):
                return binding
    return None


def init_from_openapi(path: str | Path, output_dir: str | Path = ".") -> dict[str, Any]:
    """Create OpenAPI endpoint metadata, request schemas, draft sequence, v2 contract and config."""
    document = _read_document(path, label="OpenAPI document")
    if not isinstance(document, dict):
        raise ValueError("OpenAPI document root must be an object")
    version = document.get("openapi")
    if not isinstance(version, str) or not version.startswith("3."):
        raise ValueError("only OpenAPI 3.x documents are supported")
    paths = document.get("paths")
    if not isinstance(paths, dict):
        raise ValueError("OpenAPI document must contain a paths object")

    out = Path(output_dir)
    schema_dir = out / "openapi-schemas"
    operations: list[_OpenApiOp] = []

    for path_template, path_item_raw in paths.items():
        if not isinstance(path_template, str) or not isinstance(path_item_raw, dict):
            continue
        path_item = _resolve_ref(document, path_item_raw)
        for method, operation_raw in path_item.items():
            method_upper = str(method).upper()
            if method_upper not in _METHODS:
                continue
            operation = _resolve_ref(document, operation_raw)
            if not isinstance(operation, dict):
                continue
            spec_index = len(operations)
            operation_id = str(
                operation.get("operationId") or f"{method_upper.lower()}_{spec_index + 1}"
            )
            params = tuple(_PATH_PARAM_RE.findall(path_template))
            request_schema = _json_schema_for_request(document, operation)
            schema_path: Path | None = None
            sample_body: Any = None
            if request_schema is not None:
                schema_name = _normal_name(operation_id) + ".schema.json"
                schema_path = schema_dir / schema_name
                _write_json(schema_path, request_schema)
                try:
                    sample_body = json.loads(
                        generate_schema_inputs(request_schema, count=1, seed=0)[0]
                    )
                except ValueError:
                    sample_body = None
            response_schema = _success_response_schema(document, operation)
            response_captures = tuple(_extract_schema_captures(document, response_schema))
            operations.append(
                _OpenApiOp(
                    spec_index=spec_index,
                    path_template=path_template,
                    method=method_upper,
                    operation_id=operation_id,
                    summary=str(operation.get("summary", "")),
                    params=params,
                    request_schema=request_schema,
                    schema_path=schema_path,
                    sample_body=sample_body,
                    response_schema=response_schema,
                    response_captures=response_captures,
                )
            )

    # Schedule operations in CRUD lifecycle order as path parameters become resolvable.
    remaining: list[_OpenApiOp] = list(operations)
    sequence_steps: list[dict[str, Any]] = []
    bindings: list[_CapturedBinding] = []
    used_var_names: set[str] = set()
    used_step_names: set[str] = set()
    included_indices: set[int] = set()
    included_ops: list[_OpenApiOp] = []
    skipped_reasons: dict[int, str] = {}
    unresolved_map: dict[int, list[str]] = {}

    while remaining and len(sequence_steps) < _MAX_SEQUENCE_STEPS:
        remaining.sort(key=_lifecycle_priority)
        picked_idx: int | None = None
        picked_resolved: list[tuple[str, _CapturedBinding]] = []
        for idx, op in enumerate(remaining):
            resolved_pairs: list[tuple[str, _CapturedBinding]] = []
            ok = True
            for param in op.params:
                binding = _resolve_param_binding(param, op.path_template, bindings)
                if binding is None:
                    ok = False
                    break
                resolved_pairs.append((param, binding))
            if ok:
                picked_idx = idx
                picked_resolved = resolved_pairs
                break
        if picked_idx is None:
            break

        op = remaining.pop(picked_idx)
        path_value = op.path_template
        used_capture_steps: list[str] = []
        for param, binding in picked_resolved:
            path_value = path_value.replace("{" + param + "}", "{{" + binding.variable + "}}")
            used_capture_steps.append(binding.step_name)

        base_step_name = _normal_name(op.operation_id)[:60] or f"step-{len(sequence_steps) + 1}"
        step_name = base_step_name
        suffix = 2
        while step_name in used_step_names:
            step_name = f"{base_step_name}_{suffix}"
            suffix += 1
        used_step_names.add(step_name)

        step: dict[str, Any] = {
            "name": step_name,
            "method": op.method,
            "path": path_value,
        }
        if op.sample_body is not None and op.method in {"POST", "PUT", "PATCH"}:
            step["body"] = op.sample_body
        dependencies = sorted(set(used_capture_steps))
        if dependencies:
            step["depends_on"] = dependencies

        captures: dict[str, str] = {}
        for cap in op.response_captures:
            var_name = cap.norm_name
            if not var_name or var_name in used_var_names:
                continue
            captures[var_name] = cap.pointer
            used_var_names.add(var_name)
            bindings.append(
                _CapturedBinding(
                    variable=var_name,
                    step_name=step_name,
                    snake_name=cap.snake_name,
                    producer_method=op.method,
                    producer_path=op.path_template,
                )
            )
        if captures:
            step["capture"] = captures

        sequence_steps.append(step)
        included_indices.add(op.spec_index)
        included_ops.append(op)

    for op in remaining:
        missing = [
            param
            for param in op.params
            if _resolve_param_binding(param, op.path_template, bindings) is None
        ]
        unresolved_map[op.spec_index] = missing
        if missing:
            skipped_reasons[op.spec_index] = (
                "path parameters have no earlier response capture: " + ", ".join(missing)
            )
        else:
            skipped_reasons[op.spec_index] = (
                f"exceeds maximum sequence step limit ({_MAX_SEQUENCE_STEPS})"
            )

    endpoint_records: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for op in operations:
        is_included = op.spec_index in included_indices
        endpoint_records.append({
            "operation_id": op.operation_id,
            "method": op.method,
            "path": op.path_template,
            "summary": op.summary,
            "request_schema": str(op.schema_path) if op.schema_path else None,
            "path_parameters": list(op.params),
            "sequence_included": is_included,
            "unresolved_path_parameters": unresolved_map.get(op.spec_index, []),
        })
        if not is_included:
            skipped.append({
                "operation_id": op.operation_id,
                "reason": skipped_reasons.get(op.spec_index, "not included"),
            })

    if not sequence_steps and operations:
        # A valid editable starter is preferable to an invalid empty sequence.
        first = operations[0]
        first_path = _PATH_PARAM_RE.sub("example", first.path_template)
        sequence_steps.append({
            "name": _normal_name(first.operation_id)[:60] or "openapi-starter",
            "method": first.method,
            "path": first_path,
        })

    # Derive v2 stdout.value_rules from response schemas, omitting conflicting pointers.
    merged_rules: dict[str, dict[str, str]] = {}
    conflicted_pointers: set[str] = set()
    ops_for_rules = included_ops if included_ops else operations
    for op in ops_for_rules:
        op_rules = _extract_schema_value_rules(document, op.response_schema)
        for pointer, rule in op_rules.items():
            if pointer in conflicted_pointers:
                continue
            existing = merged_rules.get(pointer)
            if existing is None:
                merged_rules[pointer] = rule
            elif existing != rule:
                del merged_rules[pointer]
                conflicted_pointers.add(pointer)

    stdout_contract: dict[str, Any] = {"mode": "json"}
    if merged_rules:
        stdout_contract["value_rules"] = dict(sorted(merged_rules.items()))
    contract_doc: dict[str, Any] = {
        "schema_version": 2,
        "name": "openapi-generated-default",
        "stdout": stdout_contract,
    }
    contract_from_dict(contract_doc)

    _write_json(out / "openapi-endpoints.json", {
        "source": str(Path(path)),
        "openapi_version": version,
        "endpoints": endpoint_records,
        "sequence_skipped": skipped,
    })
    _write_json(out / "openapi-sequence.json", {
        "schema_version": 1,
        "name": "openapi-generated-workflow",
        "steps": sequence_steps,
    })
    _write_json(out / "compatibility-contract.json", contract_doc)
    config = (
        "# Generated from an OpenAPI 3.x document. Review before running.\n"
        "[http]\nreference_url = \"http://127.0.0.1:8001\"\ncandidate_url = \"http://127.0.0.1:8002\"\nsequence = \"openapi-sequence.json\"\nnamespace_header = \"X-TwinCheck-Run-Id\"\n\n"
        "[contract]\nfile = \"compatibility-contract.json\"\n\n"
        "[output]\nformat = \"text\"\n"
    )
    (out / "twincheck.toml").write_text(config, encoding="utf-8")
    # Validate the emitted sequence before claiming the workflow is usable.
    validate_sequence(json.loads((out / "openapi-sequence.json").read_text(encoding="utf-8")))
    return {
        "openapi_version": version,
        "endpoints": len(endpoint_records),
        "sequence_steps": len(sequence_steps),
        "skipped_for_unresolved_path_parameters": len(skipped),
        "contract_value_rules": len(merged_rules),
        "output_dir": str(out),
    }


def _har_response_headers(response: dict[str, Any]) -> dict[str, str]:
    headers_map: dict[str, str] = {}
    raw_headers = response.get("headers")
    if isinstance(raw_headers, list):
        for item in raw_headers:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            value = item.get("value")
            if isinstance(name, str) and isinstance(value, str):
                headers_map[name.lower()] = value
    content = response.get("content")
    if isinstance(content, dict) and isinstance(content.get("mimeType"), str):
        headers_map.setdefault("content-type", content["mimeType"])
    return headers_map


def import_har(
    path: str | Path,
    output_path: str | Path = "har-sequence.json",
    *,
    include_prefixes: Sequence[str] = (),
    exclude_prefixes: Sequence[str] = (),
    ignore_static_assets: bool = True,
    redact_all_query: bool = False,
    max_steps: int = _MAX_SEQUENCE_STEPS,
) -> dict[str, Any]:
    """Compile a HAR archive into a local, redacted, correlated stateful sequence draft."""
    har = _read_document(path, label="HAR file")
    log = har.get("log") if isinstance(har, dict) else None
    entries = log.get("entries") if isinstance(log, dict) else None
    if not isinstance(entries, list):
        raise ValueError("HAR file must contain log.entries")
    if len(entries) > 500:
        raise ValueError("HAR import is limited to 500 entries")

    exchanges: list[RecordedExchange] = []
    pre_skipped = 0
    for entry in entries:
        if not isinstance(entry, dict):
            pre_skipped += 1
            continue
        request = entry.get("request", {})
        response = entry.get("response", {})
        if not isinstance(request, dict):
            pre_skipped += 1
            continue
        method = str(request.get("method", "GET")).upper()
        url = request.get("url")
        if not isinstance(url, str):
            pre_skipped += 1
            continue
        parsed = urlsplit(url)
        if not parsed.path.startswith("/"):
            pre_skipped += 1
            continue

        query = tuple(parse_qsl(parsed.query, keep_blank_values=True))

        body: Any = None
        post_data = request.get("postData")
        if isinstance(post_data, dict):
            mime = str(post_data.get("mimeType", "")).lower()
            text_value = post_data.get("text")
            if isinstance(text_value, str) and (
                "json" in mime or text_value.lstrip().startswith(("{", "["))
            ):
                try:
                    body = json.loads(text_value)
                except (json.JSONDecodeError, RecursionError):
                    body = None

        response_dict = response if isinstance(response, dict) else {}
        response_content = response_dict.get("content", {})
        response_text = (
            response_content.get("text") if isinstance(response_content, dict) else None
        )
        decoded_response: Any = None
        if isinstance(response_text, str) and len(response_text) <= 1_000_000:
            try:
                decoded_response = json.loads(response_text)
            except (json.JSONDecodeError, RecursionError):
                decoded_response = None

        status_raw = response_dict.get("status")
        status_int = (
            status_raw if isinstance(status_raw, int) and not isinstance(status_raw, bool) else None
        )

        exchanges.append(
            RecordedExchange(
                method=method,
                path=parsed.path,
                query=query,
                request_body=body,
                response_status=status_int,
                response_body=decoded_response,
                response_headers=_har_response_headers(response_dict),
            )
        )

    workflow = correlate_exchanges(
        exchanges,
        workflow_name="har-imported-workflow",
        step_prefix="har-step",
        include_prefixes=include_prefixes,
        exclude_prefixes=exclude_prefixes,
        ignore_static_assets=ignore_static_assets,
        redact_all_query=redact_all_query,
        max_steps=max_steps,
    )
    destination = _write_json(output_path, workflow.sequence)
    query_policy = (
        "All query-string values are replaced with <redacted>."
        if redact_all_query
        else "Secret-bearing query-string parameters and credential-like values are replaced with <redacted>; non-secret parameters are preserved."
    )
    notes: dict[str, Any] = {
        "source": str(Path(path)),
        "sequence": str(destination),
        "steps": len(workflow.sequence["steps"]),
        "skipped_entries": pre_skipped + workflow.skipped_exchanges,
        "truncated_entries": workflow.truncated_exchanges,
        "captured_variables": list(workflow.captured_variables),
        "redacted_query_params": list(workflow.redacted_query_params),
        "redactions": [
            "Authorization, Cookie and other headers are not imported.",
            query_policy,
            "Common secret/token/password fields and credential-like values in JSON bodies are replaced with <redacted>.",
            "Non-JSON request bodies are omitted.",
        ],
        "review_required": True,
    }
    _write_json(str(destination) + ".import.json", notes)
    return notes
