"""Versioned, declarative compatibility contracts.

Version 1 remains readable. Version 2 adds wildcard pointers, collection
semantics, numeric tolerances, typed value constraints and latency budgets.
Contracts never execute user code.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ._pointers import decode_pointer_segment as _decode_pointer_segment, path_matches_pattern as _path_matches, validate_pointer as _pointer_parts

CONTRACT_SCHEMA_VERSION = 2
_MAX_CONTRACT_BYTES = 1 * 1024 * 1024
_VALUE_RULE_TYPES = {"uuid", "iso8601", "integer", "non_empty_string", "regex"}


@dataclass(frozen=True)
class NumericTolerance:
    absolute: float | None = None
    relative: float | None = None

    def to_dict(self) -> dict[str, float]:
        result: dict[str, float] = {}
        if self.absolute is not None:
            result["absolute"] = self.absolute
        if self.relative is not None:
            result["relative"] = self.relative
        return result


@dataclass(frozen=True)
class ValueRule:
    type: str
    pattern: str | None = None

    def to_dict(self) -> dict[str, str]:
        result = {"type": self.type}
        if self.pattern is not None:
            result["pattern"] = self.pattern
        return result


@dataclass(frozen=True)
class OutputContract:
    """Comparison policy for one output stream."""

    mode: str = "exact"
    ignore_paths: tuple[str, ...] = ()
    unordered_arrays: tuple[str, ...] = ()
    sort_arrays_by: tuple[tuple[str, str], ...] = ()
    numeric_tolerances: tuple[tuple[str, NumericTolerance], ...] = ()
    value_rules: tuple[tuple[str, ValueRule], ...] = ()

    def to_dict(self, *, include_v2: bool = True) -> dict[str, Any]:
        result: dict[str, Any] = {"mode": self.mode, "ignore_paths": list(self.ignore_paths)}
        if include_v2:
            result["unordered_arrays"] = list(self.unordered_arrays)
            result["sort_arrays_by"] = {path: key for path, key in self.sort_arrays_by}
            result["numeric_tolerances"] = {
                path: tolerance.to_dict() for path, tolerance in self.numeric_tolerances
            }
            result["value_rules"] = {path: rule.to_dict() for path, rule in self.value_rules}
        return result


@dataclass(frozen=True)
class CompatibilityContract:
    """Rules for deciding whether two observable behaviors are compatible."""

    name: str = "default"
    stdout: OutputContract = OutputContract()
    stderr: OutputContract = OutputContract()
    compare_exit_code: bool = True
    compare_timeout: bool = True
    schema_version: int = CONTRACT_SCHEMA_VERSION
    max_latency_ratio: float | None = None
    max_latency_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        version = self.schema_version
        result: dict[str, Any] = {
            "schema_version": version,
            "name": self.name,
            "stdout": self.stdout.to_dict(include_v2=version >= 2),
            "stderr": self.stderr.to_dict(include_v2=version >= 2),
            "compare_exit_code": self.compare_exit_code,
            "compare_timeout": self.compare_timeout,
        }
        if version >= 2:
            if self.max_latency_ratio is not None:
                result["max_latency_ratio"] = self.max_latency_ratio
            if self.max_latency_ms is not None:
                result["max_latency_ms"] = self.max_latency_ms
        return result

    @property
    def sha256(self) -> str:
        encoded = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


def _validate_paths(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{label} must be an array of JSON Pointer strings")
    paths = tuple(value)
    if len(paths) != len(set(paths)):
        raise ValueError(f"{label} must not contain duplicates")
    for path in paths:
        _pointer_parts(path, label)
    return paths


def _parse_output_rule(value: Any, label: str, version: int) -> OutputContract:
    if not isinstance(value, dict):
        raise ValueError(f"contract field {label!r} must be an object")
    v1_keys = {"mode", "ignore_paths"}
    v2_keys = v1_keys | {"unordered_arrays", "sort_arrays_by", "numeric_tolerances", "value_rules"}
    allowed = v1_keys if version == 1 else v2_keys
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"unknown key(s) in {label}: {', '.join(sorted(unknown))}")
    mode = value.get("mode", "exact")
    if mode not in {"exact", "json"}:
        raise ValueError(f"{label}.mode must be 'exact' or 'json'")
    ignore_paths = _validate_paths(value.get("ignore_paths", []), f"{label}.ignore_paths")
    if ignore_paths and mode != "json":
        raise ValueError(f"{label}.ignore_paths is only valid when mode is 'json'")

    unordered = _validate_paths(value.get("unordered_arrays", []), f"{label}.unordered_arrays")
    raw_sort = value.get("sort_arrays_by", {})
    if not isinstance(raw_sort, dict) or any(not isinstance(p, str) or not isinstance(k, str) or not k.strip()
                                              for p, k in raw_sort.items()):
        raise ValueError(f"{label}.sort_arrays_by must map JSON Pointer paths to non-empty object keys")
    for path in raw_sort:
        _pointer_parts(path, f"{label}.sort_arrays_by")
    sort_by = tuple(sorted((path, key) for path, key in raw_sort.items()))

    raw_tolerances = value.get("numeric_tolerances", {})
    if not isinstance(raw_tolerances, dict):
        raise ValueError(f"{label}.numeric_tolerances must be an object keyed by JSON Pointer")
    tolerances: list[tuple[str, NumericTolerance]] = []
    for path, config in raw_tolerances.items():
        _pointer_parts(path, f"{label}.numeric_tolerances")
        if not isinstance(config, dict) or not config or set(config) - {"absolute", "relative"}:
            raise ValueError(f"{label}.numeric_tolerances[{path!r}] must contain absolute and/or relative")
        parsed: dict[str, float | None] = {}
        for field in ("absolute", "relative"):
            raw_number = config.get(field)
            if raw_number is None:
                parsed[field] = None
            elif isinstance(raw_number, bool) or not isinstance(raw_number, (int, float)) or not math.isfinite(float(raw_number)) or raw_number < 0:
                raise ValueError(f"{label}.numeric_tolerances[{path!r}].{field} must be a finite non-negative number")
            else:
                parsed[field] = float(raw_number)
        tolerances.append((path, NumericTolerance(parsed["absolute"], parsed["relative"])))

    raw_rules = value.get("value_rules", {})
    if not isinstance(raw_rules, dict):
        raise ValueError(f"{label}.value_rules must be an object keyed by JSON Pointer")
    rules: list[tuple[str, ValueRule]] = []
    for path, config in raw_rules.items():
        _pointer_parts(path, f"{label}.value_rules")
        if isinstance(config, str):
            config = {"type": config}
        if not isinstance(config, dict) or set(config) - {"type", "pattern"}:
            raise ValueError(f"{label}.value_rules[{path!r}] must be an object with type and optional pattern")
        rule_type = config.get("type")
        pattern = config.get("pattern")
        if rule_type not in _VALUE_RULE_TYPES:
            raise ValueError(f"{label}.value_rules[{path!r}].type must be one of {', '.join(sorted(_VALUE_RULE_TYPES))}")
        if rule_type == "regex":
            if not isinstance(pattern, str) or not pattern or len(pattern) > 512:
                raise ValueError(f"{label}.value_rules[{path!r}] regex requires a pattern of 1-512 characters")
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"{label}.value_rules[{path!r}] has an invalid regex: {exc}") from exc
        elif pattern is not None:
            raise ValueError(f"{label}.value_rules[{path!r}] pattern is only valid for regex")
        rules.append((path, ValueRule(rule_type, pattern)))

    if mode != "json" and (unordered or sort_by or tolerances or rules):
        raise ValueError(f"{label} advanced comparison rules are only valid when mode is 'json'")
    return OutputContract(
        mode=mode, ignore_paths=ignore_paths, unordered_arrays=unordered,
        sort_arrays_by=sort_by, numeric_tolerances=tuple(sorted(tolerances)),
        value_rules=tuple(sorted(rules)),
    )


def contract_from_dict(data: Any) -> CompatibilityContract:
    """Validate and parse a decoded v1 or v2 contract."""
    if not isinstance(data, dict):
        raise ValueError("compatibility contract must be a JSON object")
    version = data.get("schema_version", CONTRACT_SCHEMA_VERSION)
    if type(version) is not int or version not in {1, 2}:
        raise ValueError(f"unsupported contract schema_version {version!r}; expected 1 or 2")
    v1_keys = {"schema_version", "name", "stdout", "stderr", "compare_exit_code", "compare_timeout"}
    v2_keys = v1_keys | {"max_latency_ratio", "max_latency_ms"}
    unknown = set(data) - (v1_keys if version == 1 else v2_keys)
    if unknown:
        raise ValueError(f"unknown contract key(s): {', '.join(sorted(unknown))}")
    name = data.get("name", "unnamed")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("contract name must be a non-empty string")
    compare_exit_code = data.get("compare_exit_code", True)
    compare_timeout = data.get("compare_timeout", True)
    if not isinstance(compare_exit_code, bool):
        raise ValueError("compare_exit_code must be a boolean")
    if not isinstance(compare_timeout, bool):
        raise ValueError("compare_timeout must be a boolean")

    def budget(field: str) -> float | None:
        raw = data.get(field)
        if raw is None:
            return None
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)) or raw <= 0:
            raise ValueError(f"{field} must be a finite number greater than zero")
        return float(raw)

    return CompatibilityContract(
        name=name.strip(),
        stdout=_parse_output_rule(data.get("stdout", {}), "stdout", version),
        stderr=_parse_output_rule(data.get("stderr", {}), "stderr", version),
        compare_exit_code=compare_exit_code,
        compare_timeout=compare_timeout,
        schema_version=version,
        max_latency_ratio=budget("max_latency_ratio") if version == 2 else None,
        max_latency_ms=budget("max_latency_ms") if version == 2 else None,
    )


def load_contract(path: str | Path) -> CompatibilityContract:
    """Load a bounded, UTF-8 JSON contract file."""
    contract_path = Path(path)
    with contract_path.open("rb") as source:
        raw = source.read(_MAX_CONTRACT_BYTES + 1)
    if len(raw) > _MAX_CONTRACT_BYTES:
        raise ValueError("compatibility contract exceeds 1 MiB")
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ValueError("compatibility contract must be UTF-8 JSON") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid compatibility contract JSON: {exc}") from exc
    except RecursionError as exc:
        raise ValueError("compatibility contract JSON is nested too deeply") from exc
    return contract_from_dict(decoded)


def _array_index(segment: str) -> int | None:
    if segment == "0":
        return 0
    if not segment or segment.startswith("0") or not segment.isascii() or not segment.isdigit():
        return None
    return int(segment)


_IGNORED_ARRAY_VALUE = object()


def _redact_pointer(document: Any, pointer: str) -> None:
    """Apply an exact or wildcard ignore pointer in-place."""
    raw_parts = pointer[1:].split("/")
    def apply(parent: Any, index: int) -> None:
        segment = _decode_pointer_segment(raw_parts[index])
        last = index == len(raw_parts) - 1
        if segment == "*":
            children = list(parent.values()) if isinstance(parent, dict) else list(parent) if isinstance(parent, list) else []
            if last:
                if isinstance(parent, dict):
                    for key in list(parent):
                        parent.pop(key, None)
                elif isinstance(parent, list):
                    for child_index in range(len(parent)):
                        parent[child_index] = _IGNORED_ARRAY_VALUE
            else:
                for child in children:
                    apply(child, index + 1)
            return
        if last:
            if isinstance(parent, dict):
                parent.pop(segment, None)
            elif isinstance(parent, list):
                array_index = _array_index(segment)
                if array_index is not None and array_index < len(parent):
                    parent[array_index] = _IGNORED_ARRAY_VALUE
            return
        if isinstance(parent, dict) and segment in parent:
            apply(parent[segment], index + 1)
        elif isinstance(parent, list):
            array_index = _array_index(segment)
            if array_index is not None and array_index < len(parent):
                apply(parent[array_index], index + 1)
    apply(document, 0)


def _freeze_json(value: Any) -> Any:
    if value is _IGNORED_ARRAY_VALUE:
        return ("ignored-array-value",)
    if value is None:
        return ("null",)
    if isinstance(value, bool):
        return ("boolean", value)
    if isinstance(value, Decimal):
        sign, digits, exponent = value.as_tuple()
        digits = list(digits)
        while len(digits) > 1 and digits[-1] == 0:
            digits.pop()
            exponent += 1
        if not any(digits):
            sign, digits, exponent = 0, [0], 0
        return ("number", sign, tuple(digits), exponent)
    if isinstance(value, str):
        return ("string", value)
    if isinstance(value, list):
        return ("array", tuple(_freeze_json(item) for item in value))
    if isinstance(value, dict):
        return ("object", tuple(sorted((key, _freeze_json(item)) for key, item in value.items())))
    raise TypeError(f"unsupported parsed JSON value: {type(value).__name__}")


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON number {value}")


def _parse_json(text: str) -> tuple[str, Any]:
    try:
        value = json.loads(text, parse_constant=_reject_constant, parse_int=Decimal, parse_float=Decimal)
    except (json.JSONDecodeError, ValueError, InvalidOperation, RecursionError):
        return "invalid_json", text
    return "json", value


def _rule_for_path(entries: tuple[tuple[str, Any], ...], path: tuple[str, ...]) -> Any | None:
    for pattern, rule in entries:
        if _path_matches(pattern, path):
            return rule
    return None


def _valid_value(value: Any, rule: ValueRule) -> bool:
    if rule.type == "uuid":
        if not isinstance(value, str):
            return False
        try:
            uuid.UUID(value)
            return True
        except (ValueError, AttributeError):
            return False
    if rule.type == "iso8601":
        if not isinstance(value, str):
            return False
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            return True
        except ValueError:
            try:
                date.fromisoformat(value)
                return True
            except ValueError:
                return False
    if rule.type == "integer":
        return isinstance(value, Decimal) and value == value.to_integral_value()
    if rule.type == "non_empty_string":
        return isinstance(value, str) and bool(value.strip())
    if rule.type == "regex":
        return isinstance(value, str) and re.fullmatch(rule.pattern or "", value) is not None
    return False


def _numeric(value: Any) -> bool:
    return isinstance(value, Decimal) and value.is_finite()


def _equal_json(left: Any, right: Any, rule: OutputContract, path: tuple[str, ...] = ()) -> bool:
    if any(_path_matches(pointer, path) for pointer in rule.ignore_paths):
        return True
    value_rule = _rule_for_path(rule.value_rules, path)
    if value_rule is not None:
        return _valid_value(left, value_rule) and _valid_value(right, value_rule)

    tolerance = _rule_for_path(rule.numeric_tolerances, path)
    if tolerance is not None and _numeric(left) and _numeric(right):
        absolute = Decimal(str(tolerance.absolute or 0.0))
        relative = Decimal(str(tolerance.relative or 0.0))
        allowed = absolute + relative * max(abs(left), abs(right))
        return abs(left - right) <= allowed

    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _equal_json(left[key], right[key], rule, path + (str(key),)) for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return False
        sort_key = _rule_for_path(rule.sort_arrays_by, path)
        if sort_key is not None:
            def key_value(item: Any) -> str:
                raw = item.get(sort_key) if isinstance(item, dict) else None
                return json.dumps(raw, sort_keys=True, ensure_ascii=False, default=str)
            left = sorted(left, key=key_value)
            right = sorted(right, key=key_value)
            return all(_equal_json(a, b, rule, path + ("*",)) for a, b in zip(left, right))
        if any(_path_matches(pointer, path) for pointer in rule.unordered_arrays):
            remaining = list(right)
            for item in left:
                match = next((index for index, other in enumerate(remaining)
                              if _equal_json(item, other, rule, path + ("*",))), None)
                if match is None:
                    return False
                remaining.pop(match)
            return not remaining
        return all(_equal_json(a, b, rule, path + (str(index),)) for index, (a, b) in enumerate(zip(left, right)))
    if _numeric(left) and _numeric(right):
        return left == right
    return type(left) is type(right) and left == right


def json_output_equal(left_text: str, right_text: str, rule: OutputContract) -> tuple[str, bool]:
    """Compare JSON observations using the configured semantic rules."""
    left_kind, left = _parse_json(left_text)
    right_kind, right = _parse_json(right_text)
    if "invalid_json" in (left_kind, right_kind):
        return "invalid_json", False
    return "json", _equal_json(left, right, rule)


def _freeze_contract_json(value: Any, rule: OutputContract, path: tuple[str, ...] = ()) -> Any:
    if path and any(_path_matches(pointer, path) for pointer in rule.ignore_paths):
        return ("ignored",)
    value_rule = _rule_for_path(rule.value_rules, path) if path else None
    if value_rule is not None and _valid_value(value, value_rule):
        return ("value-rule", value_rule.type, value_rule.pattern)
    if isinstance(value, dict):
        items = []
        for key in sorted(value):
            child_path = path + (str(key),)
            if any(_path_matches(pointer, child_path) for pointer in rule.ignore_paths):
                continue
            items.append((key, _freeze_contract_json(value[key], rule, child_path)))
        return ("object", tuple(items))
    if isinstance(value, list):
        sort_key = _rule_for_path(rule.sort_arrays_by, path) if path else None
        if sort_key is not None:
            def key_value(item: Any) -> str:
                raw = item.get(sort_key) if isinstance(item, dict) else None
                return json.dumps(raw, sort_keys=True, ensure_ascii=False, default=str)
            ordered = sorted(value, key=key_value)
            return ("array", tuple(_freeze_contract_json(item, rule, path + ("*",)) for item in ordered))
        if path and any(_path_matches(pointer, path) for pointer in rule.unordered_arrays):
            frozen_items = [_freeze_contract_json(item, rule, path + ("*",)) for item in value]
            return ("unordered-array", tuple(sorted(frozen_items, key=repr)))
        return ("array", tuple(_freeze_contract_json(item, rule, path + (str(index),)) for index, item in enumerate(value)))
    return _freeze_json(value)


def json_output_signature(text: str, rule: OutputContract) -> tuple[str, Any]:
    """Produce a contract-aware, order-stable signature for repeat-instability detection."""
    kind, parsed = _parse_json(text)
    if kind == "invalid_json":
        return kind, parsed
    return "json", _freeze_contract_json(parsed, rule)


def json_output_repeat_consistent(left_text: str, right_text: str, rule: OutputContract) -> bool:
    """Return True if two repeated observations from the same target agree under `rule`.

    Supports all v2 rules (wildcard ignores, typed value_rules, unordered/sorted arrays,
    and numeric_tolerances). Identical raw structures are always treated as consistent
    even if a value_rule fails on both runs (that mismatch is reported against the peer,
    not misclassified as self-instability).
    """
    left_kind, left = _parse_json(left_text)
    right_kind, right = _parse_json(right_text)
    if left_kind != right_kind:
        return False
    if left_kind == "invalid_json":
        return left == right
    if _freeze_contract_json(left, rule) == _freeze_contract_json(right, rule):
        return True
    return _equal_json(left, right, rule)
