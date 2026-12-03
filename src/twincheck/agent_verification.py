"""Compact, privacy-aware verification summaries for coding agents."""
from __future__ import annotations
import json
import re
from pathlib import Path
from typing import Any

_MAX_REPORT_BYTES = 20 * 1024 * 1024
_MAX_DIFFS = 100
_MAX_VALUE_CHARS = 2000
_SECRET_KEY = re.compile(r"(?:password|passwd|secret|token|authorization|cookie|session|credential|api[_-]?key)", re.IGNORECASE)


def _escape(segment: str) -> str:
    return segment.replace("~", "~0").replace("/", "~1")


def _ignored(pointer: str, rules: list[str]) -> bool:
    parts = pointer[1:].split("/") if pointer else []
    for rule in rules:
        rule_parts = rule[1:].split("/") if isinstance(rule, str) and rule.startswith("/") else []
        if len(rule_parts) == len(parts) and all(a == "*" or a == b for a, b in zip(rule_parts, parts)):
            return True
    return False


def _safe(value: Any, *, depth: int = 0) -> Any:
    if depth > 6:
        return "<depth-limit>"
    if isinstance(value, dict):
        result = {}
        for key, child in list(value.items())[:100]:
            result[str(key)] = "<redacted>" if _SECRET_KEY.search(str(key)) else _safe(child, depth=depth + 1)
        return result
    if isinstance(value, list):
        return [_safe(item, depth=depth + 1) for item in value[:100]]
    if isinstance(value, str) and len(value) > _MAX_VALUE_CHARS:
        return value[:_MAX_VALUE_CHARS] + "…<truncated>"
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)[:_MAX_VALUE_CHARS]


def _diff(left: Any, right: Any, *, pointer: str = "", rules: list[str], output: list[dict[str, Any]]) -> None:
    sensitive_path = any(_SECRET_KEY.search(segment.replace("~1", "/").replace("~0", "~"))
                         for segment in pointer.split("/") if segment)
    if len(output) >= _MAX_DIFFS or _ignored(pointer, rules):
        return
    if type(left) is not type(right):
        output.append({"pointer": pointer or "/", "expected": "<redacted>" if sensitive_path else _safe(left),
                       "actual": "<redacted>" if sensitive_path else _safe(right)})
        return
    if isinstance(left, dict):
        for key in sorted(set(left) | set(right), key=str):
            child = (pointer + "/" + _escape(str(key))) if pointer else "/" + _escape(str(key))
            if _ignored(child, rules):
                continue
            if key not in left:
                output.append({"pointer": child, "expected": "<missing>",
                               "actual": "<redacted>" if _SECRET_KEY.search(str(key)) else _safe(right[key])})
            elif key not in right:
                output.append({"pointer": child,
                               "expected": "<redacted>" if _SECRET_KEY.search(str(key)) else _safe(left[key]),
                               "actual": "<missing>"})
            else:
                _diff(left[key], right[key], pointer=child, rules=rules, output=output)
            if len(output) >= _MAX_DIFFS:
                return
        return
    if isinstance(left, list):
        if len(left) != len(right):
            output.append({"pointer": pointer or "/", "expected": "<redacted>" if sensitive_path else _safe(left),
                       "actual": "<redacted>" if sensitive_path else _safe(right)})
            return
        for index, (expected, actual) in enumerate(zip(left, right)):
            child = (pointer + "/" + str(index)) if pointer else "/" + str(index)
            _diff(expected, actual, pointer=child, rules=rules, output=output)
            if len(output) >= _MAX_DIFFS:
                return
        return
    if left != right:
        output.append({
            "pointer": pointer or "/",
            "expected": "<redacted>" if sensitive_path else _safe(left),
            "actual": "<redacted>" if sensitive_path else _safe(right),
        })


def _parse_json(value: Any) -> Any | None:
    if not isinstance(value, str):
        return None
    try:
        return json.loads(value)
    except (json.JSONDecodeError, RecursionError):
        return None


def _contract_rules(report: dict[str, Any], stream: str) -> list[str]:
    contract = report.get("compatibility_contract", {})
    rule = contract.get(stream, {}) if isinstance(contract, dict) else {}
    paths = rule.get("ignore_paths", []) if isinstance(rule, dict) else []
    return [path for path in paths if isinstance(path, str)]


def _observation_diffs(finding: dict[str, Any], report: dict[str, Any]) -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []
    steps = finding.get("step_results")
    if isinstance(steps, list):
        rules = _contract_rules(report, "stdout")
        for step in steps:
            if not isinstance(step, dict) or not step.get("differences"):
                continue
            expected_observation = step.get("reference", {})
            actual_observation = step.get("candidate", {})
            expected = _parse_json(expected_observation.get("stdout")) if isinstance(expected_observation, dict) else None
            actual = _parse_json(actual_observation.get("stdout")) if isinstance(actual_observation, dict) else None
            if expected is not None and actual is not None:
                before = len(diffs)
                _diff(expected, actual, rules=rules, output=diffs)
                for item in diffs[before:]:
                    item["step"] = step.get("name", "step")
                    item["operation"] = str(step.get("method", "")) + " " + str(step.get("path_template", ""))
            if len(diffs) >= _MAX_DIFFS:
                break
        return diffs[:_MAX_DIFFS]

    for stream in ("stdout", "stderr"):
        expected_observation = finding.get("reference", {})
        actual_observation = finding.get("candidate", {})
        if not isinstance(expected_observation, dict) or not isinstance(actual_observation, dict):
            continue
        expected_raw, actual_raw = expected_observation.get(stream), actual_observation.get(stream)
        expected_json, actual_json = _parse_json(expected_raw), _parse_json(actual_raw)
        if expected_json is not None and actual_json is not None:
            _diff(expected_json, actual_json, rules=_contract_rules(report, stream), output=diffs)
        elif expected_raw != actual_raw:
            diffs.append({"pointer": "/" + stream, "expected": _safe(expected_raw), "actual": _safe(actual_raw)})
    if finding.get("reference", {}).get("returncode") != finding.get("candidate", {}).get("returncode"):
        diffs.append({
            "pointer": "/exit_code",
            "expected": finding.get("reference", {}).get("returncode"),
            "actual": finding.get("candidate", {}).get("returncode"),
        })
    return diffs[:_MAX_DIFFS]


def build_agent_verdict(report: dict[str, Any]) -> dict[str, Any]:
    """Return compact agent-oriented findings and safe expected/actual pointers."""
    findings = report.get("findings", [])
    if not isinstance(findings, list):
        raise ValueError("report findings must be an array")
    result_findings = []
    for index, finding in enumerate(findings, start=1):
        if not isinstance(finding, dict):
            continue
        sequence = finding.get("sequence_definition")
        if isinstance(sequence, dict):
            reproducer = {"type": "http-sequence", "sequence": _safe(sequence),
                          "sha256": finding.get("sequence_file_sha256")}
        elif isinstance(finding.get("input"), str):
            input_value = finding["input"]
            parsed = _parse_json(input_value)
            reproducer = {"type": "cli-input",
                          "input": _safe(parsed) if parsed is not None else _safe(input_value),
                          "minimized": bool(finding.get("minimized", False))}
        else:
            reproducer = {"type": "report-evidence-only"}
        result_findings.append({
            "finding": index,
            "differences": [str(item) for item in finding.get("differences", [])],
            "minimal_reproducer": reproducer,
            "json_pointer_diffs": _observation_diffs(finding, report),
        })
    found = bool(result_findings)
    return {
        "schema_version": 1,
        "tool": "TwinCheck",
        "verdict": "behavioral_difference_found" if found else "no_difference_observed",
        "scope": "executed_cases_only",
        "finding_count": len(result_findings),
        "findings": result_findings,
        "limitations": [
            "A no-difference verdict applies only to the cases and workflows executed.",
            "Expected values are reference observations, not an assertion of business correctness.",
            "Sensitive-key values are redacted; reproducer inputs are bounded and sanitized.",
        ],
    }


def load_agent_verdict(path: str | Path) -> dict[str, Any]:
    """Read a bounded TwinCheck JSON report and produce an agent verification verdict."""
    source = Path(path)
    if source.is_symlink() or source.stat().st_size > _MAX_REPORT_BYTES:
        raise ValueError("report must be a regular JSON file no larger than 20 MiB")
    try:
        report = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"invalid TwinCheck JSON report: {exc}") from exc
    if not isinstance(report, dict) or not isinstance(report.get("findings"), list):
        raise ValueError("input must be a TwinCheck JSON report containing a findings array")
    return build_agent_verdict(report)
