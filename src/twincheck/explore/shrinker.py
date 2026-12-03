"""Implementation modules for deterministic stateful HTTP exploration."""
from __future__ import annotations
import copy
import hashlib
import json
import random
import re
import time
from dataclasses import dataclass
from typing import Any, Mapping, Sequence
from .. import __version__
from ..contract import CompatibilityContract, OutputContract
from ..report import REPORT_SCHEMA_VERSION
_MAX_EXPLORE_CASES = 200
_MAX_MINIMIZATION_TRIALS = 200
_TEMPLATE_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}")
_SENSITIVE_FIELD_NAME_RE = re.compile(r"(?:pass(?:word)?|secret|token|authorization|cookie|session|credential|api[_-]?key)", re.IGNORECASE)


from ..stateful_http import run_http_sequence_comparison, validate_sequence
from .variants import SequenceVariant, _canonical, _sha256_text, _same_steps_digest, _valid_variant, _variant_sequence

def _target_failure(finding: Mapping[str, Any]) -> tuple[str, set[str]] | None:
    trace = finding.get("step_results", [])
    if not isinstance(trace, list):
        return None
    for step in trace:
        if isinstance(step, dict) and isinstance(step.get("differences"), list) and step["differences"]:
            return str(step.get("name", "")), set(str(item) for item in step["differences"])
    return None



def _preserves_target_failure(report: Mapping[str, Any], target_name: str, target_categories: set[str]) -> bool:
    for finding in report.get("findings", []):
        for step in finding.get("step_results", []):
            if step.get("name") == target_name and set(step.get("differences", [])) & target_categories:
                return True
    return False



def _minimize_steps(
    sequence: dict[str, Any],
    *,
    target_name: str,
    target_categories: set[str],
    run_candidate,
    trial_budget: int,
) -> tuple[dict[str, Any], int, bool]:
    current = copy.deepcopy(sequence)
    trials = 0
    granularity = 2
    budget_hit = False
    while len(current["steps"]) > 1 and trials < trial_budget:
        step_count = len(current["steps"])
        chunk_size = max(1, (step_count + granularity - 1) // granularity)
        accepted = False
        for start in range(0, step_count, chunk_size):
            if trials >= trial_budget:
                budget_hit = True
                break
            candidate_steps = copy.deepcopy(current["steps"][:start] + current["steps"][start + chunk_size:])
            if not candidate_steps:
                continue
            candidate = _variant_sequence(current, candidate_steps, "minimized")
            if not _valid_variant(candidate):
                continue
            trial_report = run_candidate(candidate)
            if trial_report.get("_budget_exhausted"):
                return current, trials, True
            trials += 1
            if _preserves_target_failure(trial_report, target_name, target_categories):
                current = candidate
                granularity = max(2, granularity - 1)
                accepted = True
                break
        if budget_hit:
            break
        if not accepted:
            if granularity >= step_count:
                break
            granularity = min(step_count, granularity * 2)
    if trials >= trial_budget and len(current["steps"]) > 1:
        budget_hit = True
    return current, trials, budget_hit



def _value_cost(value: Any) -> int:
    """A small, deterministic complexity measure used by value minimization."""
    if value is None:
        return 1
    if isinstance(value, bool):
        return 1 if value is False else 2
    if isinstance(value, int):
        return 1 if value == 0 else 1 + len(str(abs(value)))
    if isinstance(value, float):
        return 1 if value == 0.0 else 1 + len(str(abs(value)))
    if isinstance(value, str):
        return 1 + len(value)
    if isinstance(value, list):
        return 1 + sum(_value_cost(item) for item in value)
    if isinstance(value, dict):
        return 1 + sum(1 + len(str(key)) + _value_cost(item) for key, item in value.items())
    return len(_canonical(value))



def _shrink_candidates(value: Any) -> list[Any]:
    """Produce smaller JSON values by deleting structure or simplifying scalars."""
    candidates: list[Any] = []
    if isinstance(value, dict):
        for key in sorted(value):
            reduced = dict(value)
            del reduced[key]
            candidates.append(reduced)
            for child in _shrink_candidates(value[key]):
                reduced_child = dict(value)
                reduced_child[key] = child
                candidates.append(reduced_child)
    elif isinstance(value, list):
        for index in range(len(value)):
            candidates.append(value[:index] + value[index + 1:])
            for child in _shrink_candidates(value[index]):
                reduced_child = list(value)
                reduced_child[index] = child
                candidates.append(reduced_child)
    elif isinstance(value, bool):
        if value:
            candidates.append(False)
    elif isinstance(value, int):
        candidates.extend(item for item in (0, 1, -1) if item != value)
    elif isinstance(value, float):
        candidates.extend(item for item in (0.0, 1.0, -1.0) if item != value)
    elif isinstance(value, str):
        candidates.append("")
        if value:
            candidates.append(value[: max(1, len(value) // 2)])
            candidates.append("a")

    original_cost = _value_cost(value)
    unique: dict[str, Any] = {}
    for candidate in candidates:
        try:
            marker = _canonical(candidate)
        except (TypeError, ValueError, RecursionError):
            continue
        if marker != _canonical(value) and _value_cost(candidate) < original_cost:
            unique[marker] = candidate
    return sorted(unique.values(), key=lambda item: (_value_cost(item), len(_canonical(item)), _canonical(item)))



def _walk_value_differences(before: Any, after: Any, pointer: str = ""):
    """Yield changed body paths and candidate value fingerprints (never values)."""
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after)):
            segment = str(key).replace("~", "~0").replace("/", "~1")
            child_pointer = pointer + "/" + segment
            if key not in before:
                value = after[key]
                yield child_pointer, "added", _sha256_text(_canonical(value))[:12]
            elif key not in after:
                yield child_pointer, "removed", "missing"
            else:
                yield from _walk_value_differences(before[key], after[key], child_pointer)
        return
    if isinstance(before, list) and isinstance(after, list):
        if len(before) != len(after):
            yield pointer or "/", "array-length", str(len(after))
        for index, (left, right) in enumerate(zip(before, after)):
            yield from _walk_value_differences(left, right, pointer + f"/{index}")
        return
    try:
        equal = _canonical(before) == _canonical(after)
    except (TypeError, ValueError, RecursionError):
        equal = before == after
    if not equal:
        if after is None:
            bucket = "null"
        elif isinstance(after, bool):
            bucket = "boolean"
        elif isinstance(after, int):
            bucket = "integer"
        elif isinstance(after, float):
            bucket = "number"
        elif isinstance(after, str):
            bucket = "string"
        elif isinstance(after, list):
            bucket = "array"
        elif isinstance(after, dict):
            bucket = "object"
        else:
            bucket = type(after).__name__
        yield pointer or "/", bucket, _sha256_text(_canonical(after))[:12]



def _minimize_values(
    sequence: dict[str, Any],
    *,
    target_name: str,
    target_categories: set[str],
    run_candidate,
    trial_budget: int,
) -> tuple[dict[str, Any], int, bool]:
    """Shrink request bodies structurally and at scalar values while preserving the target mismatch."""
    current = copy.deepcopy(sequence)
    trials = 0
    budget_hit = False
    changed_any = True
    while changed_any and trials < trial_budget:
        changed_any = False
        for step_index, step in enumerate(list(current.get("steps", []))):
            if "body" not in step:
                continue
            candidates = _shrink_candidates(step["body"])
            for smaller_body in candidates:
                if trials >= trial_budget:
                    budget_hit = True
                    break
                changed_steps = copy.deepcopy(current["steps"])
                changed_steps[step_index]["body"] = smaller_body
                candidate = _variant_sequence(current, changed_steps, "value-minimized")
                if not _valid_variant(candidate):
                    continue
                if _same_steps_digest(candidate) == _same_steps_digest(current):
                    continue
                trial_report = run_candidate(candidate)
                if trial_report.get("_budget_exhausted"):
                    return current, trials, True
                trials += 1
                if _preserves_target_failure(trial_report, target_name, target_categories):
                    current = candidate
                    changed_any = True
                    break
            if changed_any or budget_hit:
                break
        if budget_hit:
            break
    if trials >= trial_budget and changed_any:
        budget_hit = True
    return current, trials, budget_hit


