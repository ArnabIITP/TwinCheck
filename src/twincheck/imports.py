"""Import OpenAPI 3.x descriptions and HAR traffic into reviewable TwinCheck files.

Imports are local and offline. HAR cookies, authorization headers, query values,
and common secret-bearing JSON fields are redacted by default.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from .schema import generate_schema_inputs
from .stateful_http import validate_sequence

_MAX_IMPORT_BYTES = 20 * 1024 * 1024
_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
from ._privacy import SENSITIVE_KEY_RE as _SECRET_KEY, looks_like_secret_value
_ID_KEY = re.compile(r"(?:^id$|_id$|Id$)", re.I)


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
            import yaml  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ValueError(f"{label} is not valid UTF-8 JSON; YAML requires the optional openapi extra") from exc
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


def _rewrite_component_refs(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: (child.replace("#/components/schemas/", "#/$defs/") if key == "$ref" and isinstance(child, str)
                      else _rewrite_component_refs(child)) for key, child in value.items()}
    if isinstance(value, list):
        return [_rewrite_component_refs(item) for item in value]
    return value


def _json_schema_for_request(document: dict[str, Any], operation: dict[str, Any]) -> dict[str, Any] | None:
    body = _resolve_ref(document, operation.get("requestBody"))
    if not isinstance(body, dict):
        return None
    content = body.get("content", {})
    if not isinstance(content, dict):
        return None
    media = content.get("application/json") or content.get("application/*+json")
    if not isinstance(media, dict):
        media = next((v for k, v in content.items() if k.endswith("+json") and isinstance(v, dict)), None)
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
        result = {"$schema": "https://json-schema.org/draft/2020-12/schema",
                  "$defs": defs, **result}
    return _rewrite_component_refs(result)


def _success_response_schema(document: dict[str, Any], operation: dict[str, Any]) -> dict[str, Any] | None:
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
            (v for k, v in content.items() if (k == "application/*+json" or k.endswith("+json")) and isinstance(v, dict)),
            None,
        )
        if isinstance(media, dict):
            schema = media.get("schema")
            if isinstance(schema, dict):
                return _resolve_ref(document, schema)
    return None


def _schema_properties(schema: Any) -> dict[str, Any]:
    if isinstance(schema, dict) and isinstance(schema.get("properties"), dict):
        return schema["properties"]
    return {}


def _normal_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", value)


def init_from_openapi(path: str | Path, output_dir: str | Path = ".") -> dict[str, Any]:
    """Create OpenAPI endpoint metadata, request schemas, draft sequence and config."""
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
    endpoint_records: list[dict[str, Any]] = []
    sequence_steps: list[dict[str, Any]] = []
    captured: dict[str, str] = {}
    skipped: list[dict[str, str]] = []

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
            operation_id = str(operation.get("operationId") or f"{method_upper.lower()}_{len(endpoint_records) + 1}")
            params = re.findall(r"\{([^{}]+)\}", path_template)
            path_value = path_template
            unresolved: list[str] = []
            used_capture_steps: list[str] = []
            for param in params:
                normalized = _normal_name(param)
                if normalized in captured:
                    path_value = path_value.replace("{" + param + "}", "{{" + normalized + "}}")
                    used_capture_steps.append(captured[normalized])
                else:
                    unresolved.append(param)

            request_schema = _json_schema_for_request(document, operation)
            schema_path = None
            sample_body: Any = None
            if request_schema is not None:
                schema_name = _normal_name(operation_id) + ".schema.json"
                schema_path = schema_dir / schema_name
                _write_json(schema_path, request_schema)
                try:
                    sample_body = json.loads(generate_schema_inputs(request_schema, count=1, seed=0)[0])
                except ValueError:
                    sample_body = None
            response_schema = _success_response_schema(document, operation)
            response_properties = _schema_properties(response_schema)
            endpoint_records.append({
                "operation_id": operation_id,
                "method": method_upper,
                "path": path_template,
                "summary": operation.get("summary", ""),
                "request_schema": str(schema_path) if schema_path else None,
                "path_parameters": params,
                "sequence_included": not unresolved,
                "unresolved_path_parameters": unresolved,
            })
            if unresolved:
                skipped.append({"operation_id": operation_id, "reason": "path parameters have no earlier response capture: " + ", ".join(unresolved)})
                continue
            step: dict[str, Any] = {
                "name": _normal_name(operation_id)[:60] or f"step-{len(sequence_steps) + 1}",
                "method": method_upper,
                "path": path_value,
            }
            if sample_body is not None and method_upper in {"POST", "PUT", "PATCH"}:
                step["body"] = sample_body
            dependencies = sorted(set(used_capture_steps))
            if dependencies:
                step["depends_on"] = dependencies
            captures: dict[str, str] = {}
            for property_name in response_properties:
                normalized = _normal_name(str(property_name))
                if _ID_KEY.search(str(property_name)) and normalized and normalized not in captured:
                    captures[normalized] = "/body/" + str(property_name).replace("~", "~0").replace("/", "~1")
            if captures:
                step["capture"] = captures
            sequence_steps.append(step)
            for variable in captures:
                captured[variable] = step["name"]

    if not sequence_steps and endpoint_records:
        # A valid editable starter is preferable to an invalid empty sequence.
        first = endpoint_records[0]
        first_path = re.sub(r"\{[^{}]+\}", "example", str(first["path"]))
        sequence_steps.append({
            "name": _normal_name(str(first["operation_id"]))[:60] or "openapi-starter",
            "method": first["method"],
            "path": first_path,
        })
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
    _write_json(out / "compatibility-contract.json", {
        "schema_version": 2,
        "name": "openapi-generated-default",
        "stdout": {"mode": "json"},
    })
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
        "output_dir": str(out),
    }


def _redact_json(value: Any, path: tuple[str, ...] = ()) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if _SECRET_KEY.search(str(key)):
                result[key] = "<redacted>"
            else:
                result[key] = _redact_json(item, path + (str(key),))
        return result
    if isinstance(value, list):
        return [_redact_json(item, path) for item in value[:100]]
    if isinstance(value, str):
        if looks_like_secret_value(value):
            return "<redacted>"
        if len(value) > 100_000:
            return value[:100_000] + "<truncated>"
    return value


def import_har(path: str | Path, output_path: str | Path = "har-sequence.json") -> dict[str, Any]:
    """Compile a HAR archive into a local, redacted stateful sequence draft."""
    har = _read_document(path, label="HAR file")
    log = har.get("log") if isinstance(har, dict) else None
    entries = log.get("entries") if isinstance(log, dict) else None
    if not isinstance(entries, list):
        raise ValueError("HAR file must contain log.entries")
    if len(entries) > 500:
        raise ValueError("HAR import is limited to 500 entries")
    steps: list[dict[str, Any]] = []
    captured_values: dict[str, str] = {}
    capture_producer: dict[str, str] = {}
    skipped = 0
    for entry in entries:
        if not isinstance(entry, dict):
            skipped += 1
            continue
        request = entry.get("request", {})
        response = entry.get("response", {})
        if not isinstance(request, dict):
            skipped += 1
            continue
        method = str(request.get("method", "GET")).upper()
        if method not in _METHODS - {"HEAD", "OPTIONS"}:
            skipped += 1
            continue
        url = request.get("url")
        if not isinstance(url, str):
            skipped += 1
            continue
        parsed = urlsplit(url)
        if not parsed.path.startswith("/"):
            skipped += 1
            continue
        query = [(key, "<redacted>") for key, _ in parse_qsl(parsed.query, keep_blank_values=True)]
        request_path = parsed.path + (("?" + urlencode(query)) if query else "")
        used_variables: list[str] = []
        for name, value in list(captured_values.items()):
            if value and value in request_path:
                request_path = request_path.replace(value, "{{" + name + "}}")
                used_variables.append(name)

        body: Any = None
        post_data = request.get("postData")
        if isinstance(post_data, dict):
            mime = str(post_data.get("mimeType", "")).lower()
            text_value = post_data.get("text")
            if isinstance(text_value, str) and ("json" in mime or text_value.lstrip().startswith(("{", "["))):
                try:
                    body = _redact_json(json.loads(text_value))
                except (json.JSONDecodeError, RecursionError):
                    body = None

        step_name = f"har-step-{len(steps) + 1}"
        step: dict[str, Any] = {"name": step_name, "method": method, "path": request_path}
        if body is not None:
            step["body"] = body
        if used_variables:
            dependencies = sorted({capture_producer[name] for name in used_variables if name in capture_producer})
            if dependencies:
                step["depends_on"] = dependencies

        captures: dict[str, str] = {}
        response_content = response.get("content", {}) if isinstance(response, dict) else {}
        response_text = response_content.get("text") if isinstance(response_content, dict) else None
        if isinstance(response_text, str) and len(response_text) <= 1_000_000:
            try:
                decoded = json.loads(response_text)
            except (json.JSONDecodeError, RecursionError):
                decoded = None
            if isinstance(decoded, dict):
                for key, value in decoded.items():
                    if _ID_KEY.search(str(key)) and isinstance(value, (str, int)) and not isinstance(value, bool):
                        variable = _normal_name(str(key))
                        if variable and variable not in captured_values:
                            captures[variable] = "/body/" + str(key).replace("~", "~0").replace("/", "~1")
                            captured_values[variable] = str(value)
                            capture_producer[variable] = step_name
        if captures:
            step["capture"] = captures
        steps.append(step)

    sequence = {"schema_version": 1, "name": "har-imported-workflow", "steps": steps}
    validate_sequence(sequence)
    destination = _write_json(output_path, sequence)
    notes = {
        "source": str(Path(path)),
        "sequence": str(destination),
        "steps": len(steps),
        "skipped_entries": skipped,
        "redactions": [
            "Authorization, Cookie and other headers are not imported.",
            "Query-string values are replaced with <redacted>.",
            "Common secret/token/password fields in JSON bodies are replaced with <redacted>.",
            "Non-JSON request bodies are omitted.",
        ],
        "review_required": True,
    }
    _write_json(str(destination) + ".import.json", notes)
    return notes
